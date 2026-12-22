"""Zero-token deterministic runtime bug audit (Phase 2).

Detects real application defects without LLM or vision API calls:
- API_HTTP_ERROR: Same-origin fetch/xhr responses with status >= 400
- UNCAUGHT_PAGE_ERROR: Uncaught runtime JS exceptions (pageerror)
- BROKEN_IMAGE: Visible <img> elements with complete === true && naturalWidth === 0
- HORIZONTAL_OVERFLOW: documentElement.scrollWidth > documentElement.clientWidth + 2
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]

RUNTIME_BUG_RULES: tuple[dict[str, Any], ...] = (
    {
        "id": "API_HTTP_ERROR",
        "shortDescription": {"text": "Same-origin fetch/XHR request returned HTTP >= 400."},
    },
    {
        "id": "UNCAUGHT_PAGE_ERROR",
        "shortDescription": {"text": "Uncaught JavaScript runtime exception (pageerror) observed."},
    },
    {
        "id": "BROKEN_IMAGE",
        "shortDescription": {"text": "Visible <img> element failed to load (complete && naturalWidth === 0)."},
    },
    {
        "id": "HORIZONTAL_OVERFLOW",
        "shortDescription": {"text": "Document-level horizontal layout overflow detected."},
    },
)

_NODE_AUDIT_SCRIPT = r"""
const { chromium } = require('@playwright/test');

(async () => {
  const targetUrl = process.env.AUDIT_TARGET_URL;
  const storageState = process.env.AUDIT_STORAGE_STATE || undefined;
  let extraHeaders = undefined;
  if (process.env.AUDIT_EXTRA_HEADERS) {
    try { extraHeaders = JSON.parse(process.env.AUDIT_EXTRA_HEADERS); } catch (_) {}
  }
  const targetOrigin = new URL(targetUrl).origin;
  const findings = [];
  const seen = new Set();
  const pushFinding = (f) => {
    const key = `${f.rule_id}|${f.level}|${f.message}`;
    if (!seen.has(key)) {
      seen.add(key);
      findings.push(f);
    }
  };

  let browser;
  try {
    browser = await chromium.launch({ headless: true });
    const ctxOpts = { viewport: { width: 1280, height: 720 } };
    if (storageState) ctxOpts.storageState = storageState;
    if (extraHeaders) ctxOpts.extraHTTPHeaders = extraHeaders;
    const context = await browser.newContext(ctxOpts);
    const page = await context.newPage();

    page.on('pageerror', (err) => {
      const msg = (err && err.message) ? String(err.message) : String(err);
      pushFinding({
        rule_id: 'UNCAUGHT_PAGE_ERROR',
        level: 'error',
        message: `Uncaught page error: ${msg.slice(0, 300)}`,
      });
    });

    page.on('response', (res) => {
      try {
        const status = res.status();
        if (status < 400) return;
        const req = res.request();
        const rtype = req.resourceType();
        if (rtype !== 'fetch' && rtype !== 'xhr') return;
        const resUrl = res.url();
        const resOrigin = new URL(resUrl).origin;
        if (resOrigin !== targetOrigin) return;
        pushFinding({
          rule_id: 'API_HTTP_ERROR',
          level: status >= 500 ? 'error' : 'warning',
          status,
          method: req.method(),
          url: resUrl,
          message: `Same-origin ${rtype.toUpperCase()} ${req.method()} ${resUrl} returned HTTP ${status}`,
        });
      } catch (_) {}
    });

    try {
      await page.goto(targetUrl, { waitUntil: 'networkidle', timeout: 20000 });
    } catch (_) {
      await page.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: 20000 }).catch(() => {});
    }

    // Settle two animation frames for layout & image completion checks (no fixed sleeps)
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));

    const domAudit = await page.evaluate(() => {
      const brokenImages = [];
      for (const img of Array.from(document.querySelectorAll('img'))) {
        const style = window.getComputedStyle(img);
        if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
          continue;
        }
        const rect = img.getBoundingClientRect();
        const attrW = img.getAttribute('width');
        const attrH = img.getAttribute('height');
        // Exclude explicit 0x0 or 1x1 tracking pixels
        if ((attrW === '0' || attrW === '1') && (attrH === '0' || attrH === '1')) {
          continue;
        }
        if (rect.width === 1 && rect.height === 1) {
          continue;
        }
        if (img.complete === true && img.naturalWidth === 0) {
          brokenImages.push({
            src: img.currentSrc || img.getAttribute('src') || '(no src)',
            alt: img.getAttribute('alt') || '',
          });
        }
      }
      const de = document.documentElement;
      const scrollWidth = de ? de.scrollWidth : 0;
      const clientWidth = de ? de.clientWidth : 0;
      return {
        brokenImages,
        overflow: scrollWidth > clientWidth + 2,
        scrollWidth,
        clientWidth,
      };
    });

    for (const bi of domAudit.brokenImages || []) {
      pushFinding({
        rule_id: 'BROKEN_IMAGE',
        level: 'warning',
        src: bi.src,
        message: `Broken visible image (naturalWidth === 0): ${String(bi.src).slice(0, 200)}`,
      });
    }
    if (domAudit.overflow) {
      pushFinding({
        rule_id: 'HORIZONTAL_OVERFLOW',
        level: 'warning',
        scroll_width: domAudit.scrollWidth,
        client_width: domAudit.clientWidth,
        message: `Document horizontal overflow detected: scrollWidth (${domAudit.scrollWidth}px) > clientWidth (${domAudit.clientWidth}px) + 2px`,
      });
    }

    await context.close();
    console.log(JSON.stringify({ ok: true, findings }));
  } catch (err) {
    console.log(JSON.stringify({ ok: false, error: String(err), findings }));
  } finally {
    if (browser) await browser.close().catch(() => {});
  }
})();
"""


def _origin_of(url: str) -> str:
    try:
        p = urlparse(url)
        if p.scheme and p.netloc:
            return f"{p.scheme.lower()}://{p.netloc.lower()}"
    except Exception:
        pass
    return ""


def summarize_findings(findings: list[dict[str, Any]]) -> dict[str, Any]:
    by_rule: dict[str, int] = {}
    errors = 0
    warnings = 0
    for f in findings:
        rid = str(f.get("rule_id") or "UNKNOWN")
        by_rule[rid] = by_rule.get(rid, 0) + 1
        if str(f.get("level") or "").lower() == "error":
            errors += 1
        else:
            warnings += 1
    return {
        "total": len(findings),
        "errors": errors,
        "warnings": warnings,
        "by_rule": by_rule,
    }


def extract_execution_telemetry_findings(
    evidence_paths: Iterable[str | Path],
    base_url: str,
) -> list[dict[str, Any]]:
    """Extract same-origin API_HTTP_ERROR and UNCAUGHT_PAGE_ERROR from Playwright execution.json files."""
    target_origin = _origin_of(base_url)
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for ep in evidence_paths or ():
        p = Path(ep)
        if not p.exists() or p.suffix.lower() != ".json":
            continue
        try:
            payload = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        for t in payload.get("tests", []) if isinstance(payload, dict) else []:
            for obs in t.get("observations", []) if isinstance(t, dict) else []:
                for pe in obs.get("page_errors", []) or []:
                    msg = f"Uncaught page error: {str(pe)[:300]}"
                    key = ("UNCAUGHT_PAGE_ERROR", "error", msg)
                    if key not in seen:
                        seen.add(key)
                        out.append({"rule_id": "UNCAUGHT_PAGE_ERROR", "level": "error", "message": msg})
                for ne in obs.get("network_errors", []) or []:
                    if not isinstance(ne, dict):
                        continue
                    status = int(ne.get("status") or 0)
                    if status < 400:
                        continue
                    ne_url = str(ne.get("url") or "")
                    if target_origin and ne_url and _origin_of(ne_url) != target_origin:
                        continue
                    rtype = str(ne.get("resource_type") or ne.get("resourceType") or "fetch").lower()
                    if rtype not in ("fetch", "xhr", ""):
                        continue
                    level = "error" if status >= 500 else "warning"
                    method = str(ne.get("method") or "GET").upper()
                    msg = f"Same-origin {rtype.upper() or 'API'} {method} {ne_url} returned HTTP {status}"
                    key = ("API_HTTP_ERROR", level, msg)
                    if key not in seen:
                        seen.add(key)
                        out.append({
                            "rule_id": "API_HTTP_ERROR",
                            "level": level,
                            "status": status,
                            "method": method,
                            "url": ne_url,
                            "message": msg,
                        })
    return out


def run_runtime_bug_audit(
    target_url: str,
    *,
    storage_state_path: Optional[str | Path] = None,
    extra_http_headers: Optional[dict[str, str]] = None,
    evidence_paths: Iterable[str | Path] = (),
    timeout_s: int = 35,
) -> dict[str, Any]:
    """Run zero-token Playwright DOM + network + pageerror audit and merge execution telemetry."""
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(item: dict[str, Any]) -> None:
        key = (str(item.get("rule_id") or ""), str(item.get("level") or ""), str(item.get("message") or ""))
        if key not in seen:
            seen.add(key)
            findings.append(item)

    for tel_f in extract_execution_telemetry_findings(evidence_paths, target_url):
        _add(tel_f)

    env = dict(os.environ)
    env["AUDIT_TARGET_URL"] = target_url
    if storage_state_path and Path(storage_state_path).exists():
        env["AUDIT_STORAGE_STATE"] = str(Path(storage_state_path).resolve())
    else:
        env.pop("AUDIT_STORAGE_STATE", None)
    if extra_http_headers:
        env["AUDIT_EXTRA_HEADERS"] = json.dumps(extra_http_headers)
    else:
        env.pop("AUDIT_EXTRA_HEADERS", None)

    audit_error = ""
    try:
        proc = subprocess.run(
            ["node", "-e", _NODE_AUDIT_SCRIPT],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        raw_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if raw_lines:
            data = json.loads(raw_lines[-1])
            for f in data.get("findings") or []:
                if isinstance(f, dict) and f.get("rule_id"):
                    _add(f)
            if not data.get("ok") and data.get("error"):
                audit_error = str(data["error"])[:300]
        elif proc.returncode != 0:
            audit_error = (proc.stderr or "node runtime audit failed")[:300]
    except Exception as exc:
        audit_error = str(exc)[:300]

    report: dict[str, Any] = {
        "url": target_url,
        "findings": findings,
        "summary": summarize_findings(findings),
    }
    if audit_error:
        report["audit_error"] = audit_error
    return report


def build_runtime_bug_sarif_results(
    findings: Iterable[dict[str, Any]],
    spec_uri: str = "playwright.spec.ts",
) -> list[dict[str, Any]]:
    """Convert structured runtime bug findings into SARIF 2.1.0 result objects."""
    norm_uri = str(spec_uri or "playwright.spec.ts").replace("\\", "/")
    out: list[dict[str, Any]] = []
    for f in findings or ():
        if not isinstance(f, dict):
            continue
        rid = str(f.get("rule_id") or "")
        if rid not in {r["id"] for r in RUNTIME_BUG_RULES}:
            continue
        lvl = "error" if str(f.get("level") or "").lower() == "error" else "warning"
        out.append(
            {
                "ruleId": rid,
                "level": lvl,
                "message": {"text": str(f.get("message") or rid)},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": norm_uri}}}],
            }
        )
    return out
