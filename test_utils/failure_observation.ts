/** Capture live accessibility facts without changing test actions or assertions. */
import fs from 'node:fs';
import path from 'node:path';
import { test as base } from '@playwright/test';
import { createQueryCapture, type RoleQuery } from './query_evidence';

export const test = base.extend<{ qaFailureObservation: void; qaQueryCapture: ReturnType<typeof createQueryCapture>; qaRoleQuery: RoleQuery }>({
  qaQueryCapture: [async ({ page }, use, testInfo) => {
    const capture = createQueryCapture(page, testInfo, (title, body) => base.step(title, body));
    try { await use(capture); } finally { await capture.finish(); }
  }, { auto: true }],
  qaRoleQuery: async ({ qaQueryCapture }, use) => { await use(qaQueryCapture.query); },
  qaFailureObservation: [async ({ page }, use, testInfo) => {
    const consoleErrors: string[] = [];
    const pageErrors: string[] = [];
    const networkErrors: Array<{ status: number; url: string }> = [];
    const onConsole = (msg: { type: () => string; text: () => string }) => {
      if (msg.type() === 'error' && consoleErrors.length < 20) consoleErrors.push(msg.text().slice(0, 300));
    };
    const onPageError = (err: Error) => {
      if (pageErrors.length < 20) pageErrors.push((err?.message || String(err)).slice(0, 300));
    };
    const onResponse = (res: { status: () => number; url: () => string }) => {
      const status = res.status();
      if (status >= 400 && networkErrors.length < 20) {
        networkErrors.push({ status, url: res.url().slice(0, 200) });
      }
    };
    page.on('console', onConsole);
    page.on('pageerror', onPageError);
    page.on('response', onResponse);
    let testBodyError: unknown = null;
    try {
      await use();
    } catch (err) {
      testBodyError = err;
    } finally {
      page.off('console', onConsole);
      page.off('pageerror', onPageError);
      page.off('response', onResponse);
    }
    const baseOrigin = (() => {
      try { return new URL(page.url()).origin; } catch { return ''; }
    })();
    const serverErrors = networkErrors.filter((ne) => {
      if (ne.status < 500) return false;
      if (!baseOrigin) return true;
      try { return new URL(ne.url).origin === baseOrigin; } catch { return true; }
    });
    if (!testBodyError && testInfo.expectedStatus === 'passed' && serverErrors.length > 0) {
      testBodyError = new Error(`Backend HTTP 5xx regression detected: ${JSON.stringify(serverErrors.slice(0, 3))}`);
    }
    const isFailure = Boolean(testBodyError) || ['failed', 'timedOut', 'interrupted'].includes(testInfo.status || '');
    const forceDomCapture = process.env.QA_WRITE_FAILURE_DOM_SNAPSHOT === '1';
    if ((!forceDomCapture && (!process.env.QA_RUN_ID || !process.env.QA_EXECUTION_ID))
        || testInfo.expectedStatus !== 'passed'
        || !isFailure) {
      if (testBodyError) throw testBodyError;
      return;
    }
    // Capture compact live failure-time DOM snapshot while page is still open (for grounded ActiveHealer repair)
    let failureDomSnapshot: Record<string, unknown> | null = null;
    try {
      const errMsg = testBodyError instanceof Error ? testBodyError.message : String(testBodyError || testInfo.error?.message || '');
      const domData = await page.evaluate(() => {
        const norm = (s: unknown) => String(s || '').replace(/\s+/g, ' ').trim();
        const isVis = (el: Element) => {
          try {
            const st = window.getComputedStyle(el);
            if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          } catch { return false; }
        };
        const nodes = Array.from(document.querySelectorAll('a,button,input,select,textarea,[role],[data-testid],[data-test],[data-cy]'));
        const interactive: Array<Record<string, unknown>> = [];
        for (const el of nodes) {
          if (interactive.length >= 80) break;
          if (!isVis(el)) continue;
          const tag = el.tagName.toLowerCase();
          const role = norm(el.getAttribute('role')) || (tag === 'select' ? 'combobox' : tag === 'textarea' ? 'textbox' : tag === 'a' ? 'link' : tag === 'button' ? 'button' : tag === 'input' ? ((el.getAttribute('type') || 'text').toLowerCase()) : '');
          const ariaLabel = norm(el.getAttribute('aria-label'));
          const id = norm(el.getAttribute('id'));
          const nameAttr = norm(el.getAttribute('name'));
          const dataTestId = norm(el.getAttribute('data-testid') || el.getAttribute('data-test') || el.getAttribute('data-cy'));
          const inp = el as HTMLInputElement;
          const val = (tag === 'input' || tag === 'select' || tag === 'textarea') && (el.getAttribute('type') || '').toLowerCase() !== 'password' ? norm(inp.value) : '';
          const checked = (tag === 'input' && ['checkbox', 'radio'].includes((el.getAttribute('type') || '').toLowerCase())) ? Boolean(inp.checked) : null;
          interactive.push({
            tag, role, name: ariaLabel || norm(el.textContent).slice(0, 80),
            id, nameAttr, dataTestId, value: val, checked, visible: true,
          });
        }
        const visibleText = norm((document.body && document.body.innerText) || '').split(/\n+/).map(norm).filter(Boolean).slice(0, 40);
        return { url: location.href, interactive, visible_text: visibleText };
      });
      failureDomSnapshot = { ...domData, error: errMsg.slice(0, 600), captured_at_ms: Date.now() };
      const outDir = testInfo.outputDir;
      if (outDir) {
        fs.mkdirSync(outDir, { recursive: true });
        fs.writeFileSync(path.join(outDir, 'failure_dom_snapshot.json'), JSON.stringify(failureDomSnapshot, null, 2), 'utf8');
      }
      await testInfo.attach('failure-dom-snapshot', {
        body: Buffer.from(JSON.stringify(failureDomSnapshot), 'utf8'),
        contentType: 'application/json',
      });
    } catch {
      // Best-effort live DOM capture; never mask original test error
    }
    if (!process.env.QA_RUN_ID || !process.env.QA_EXECUTION_ID) {
      if (testBodyError) throw testBodyError;
      return;
    }
    const observation = {
      version: 1, run_id: process.env.QA_RUN_ID, execution_id: process.env.QA_EXECUTION_ID,
      spec_file: testInfo.file, test_id: testInfo.testId, retry: testInfo.retry,
      phase: 'TEST_TEARDOWN', status: 'UNAVAILABLE', captured_at_ms: Date.now(),
      snapshot: '', redacted: false, capture_module: import.meta.url,
      reason: 'Capture unavailable',
      console_errors: consoleErrors,
      page_errors: pageErrors,
      network_errors: networkErrors,
    };
    try {
      let snapshot = '';
      for (const depth of [12, 8, 6, 4, 3, 2]) {
        try {
          const candidate = await page.ariaSnapshot({ depth, timeout: 3000 });
          if (candidate && Buffer.byteLength(candidate, 'utf8') <= 128 * 1024) {
            snapshot = candidate;
            break;
          }
        } catch {
          // Try lower depth if timeout or error
        }
      }
      if (!snapshot) {
        try {
          const candidate = await page.locator('main, [role="main"], #content, body').first().ariaSnapshot({ depth: 4, timeout: 2000 });
          if (candidate && Buffer.byteLength(candidate, 'utf8') <= 128 * 1024) {
            snapshot = candidate;
          }
        } catch {}
      }
      if (!snapshot) {
        throw new Error('Snapshot exceeds bounded capture size');
      }
      for (const [key, value] of Object.entries(process.env)) {
        if (value && /PASSWORD|TOKEN|SECRET|API_KEY|TEST_EMAIL/i.test(key)
            && snapshot.includes(value)) {
          snapshot = snapshot.split(value).join('[REDACTED]');
          observation.redacted = true;
        }
      }
      if (Buffer.byteLength(snapshot, 'utf8') > 128 * 1024)
        throw new Error('Redacted snapshot exceeds bounded capture size');
      observation.snapshot = snapshot;
      observation.status = 'CAPTURED';
      observation.reason = '';
    } catch {
      // Unavailable capture remains explicit and cannot supply repair selectors.
    }
    observation.captured_at_ms = Date.now();
    await testInfo.attach('qa-failure-observation', {
      body: Buffer.from(JSON.stringify(observation), 'utf8'), contentType: 'application/json',
    });
    if (testBodyError) throw testBodyError;
  }, { auto: true }],
});
