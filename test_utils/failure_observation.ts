/** Capture live accessibility facts without changing test actions or assertions. */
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
    if (!process.env.QA_RUN_ID || !process.env.QA_EXECUTION_ID
        || testInfo.expectedStatus !== 'passed'
        || (!testBodyError && !['failed', 'timedOut', 'interrupted'].includes(testInfo.status || ''))) {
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
