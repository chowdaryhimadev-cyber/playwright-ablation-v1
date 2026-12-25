"""
validators/action_ablation.py
=============================
Mutation-style Action Ablation Verifier for generated Playwright specs.

Given a compiled `.spec.ts` (and its Page Object) that already PASSED normal
Playwright execution, creates ablated copies where state-mutating action steps
are neutralized while preserving `page.goto(...)` and leading login-setup steps:
  - `full_workflow`   : neutralizes all non-login workflow actions.
  - `business_action` : selectively neutralizes core business mutations
                        (create/fill/toggle/add/delete/submit) while leaving
                        pure navigation links intact so navigation-only
                        assertions are exposed as `SURVIVED`.

Classifies each run cleanly:
  - KILLED   : Normal test PASSED and ablated test FAILED on a workflow assertion.
  - SURVIVED : Normal test PASSED and ablated test ALSO PASSED (vacuous assertion).
  - ERROR    : Infrastructure/timeout/browser crash (NEVER classified as KILLED).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_logger = logging.getLogger(__name__)


_LOGIN_FILL_RE = re.compile(r"(?:user(?:name)?|email|login|pass(?:word|code)?|pin)", re.I)
_LOGIN_CLICK_RE = re.compile(r"(?:login|log_?in|sign_?in|auth(?:enticate)?)", re.I)
_ACTION_CALL_RE = re.compile(
    r"^\s*await\s+(?:this\.(?P<prop>[A-Za-z0-9_]+)|(?P<page>page))\.(?P<method>click|dblclick|fill|pressSequentially|press|selectOption|check|uncheck|hover|dragTo|setInputFiles)\s*\("
)
_SPEC_ACTION_CALL_RE = re.compile(
    r"^\s*await\s+(?!page\.goto\b)(?P<target>.+?)\.(?P<method>click|dblclick|fill|pressSequentially|press|selectOption|check|uncheck|hover|dragTo|setInputFiles|executeWorkflow|executeStep\d+)\s*\("
)
_POM_EXEC_METHOD_RE = re.compile(r"\basync\s+(executeWorkflow|executeStep\d+)\s*\(")
_NAV_ONLY_PROP_RE = re.compile(
    r"(?:link|nav|menu|home|products|cart|viewCart|completed|active|all|back|tab|header|footer)$",
    re.I,
)
_BUSINESS_CLICK_PROP_RE = re.compile(
    r"(?:add|delete|remove|toggle|complete|submit|finish|checkout|save|create|update|confirm|clear|continue|search|apply|button)",
    re.I,
)
_INFRA_ERROR_RE = re.compile(
    r"(?:browserType\.launch|Executable doesn't exist|Host system is missing dependencies|"
    r"No tests found|Cannot find module|SyntaxError|ReferenceError:\s*require is not defined|"
    r"Missing required external fixture env var:|"
    r"Please run the following command to download new browsers|"
    r"Target page, context or browser has been closed|Browser closed|"
    r"ERR_CONNECTION_REFUSED|ERR_NAME_NOT_RESOLVED|ECONNREFUSED|net::ERR_|"
    r"page\.goto: Timeout \d+ms exceeded|\b50[0234]\b.*(?:Bad Gateway|Service Unavailable|Internal Server Error))",
    re.I,
)
_COMPILE_OR_RUNTIME_CRASH_RE = re.compile(
    r"(?:(?:^|\n)\s*(?:ReferenceError|TypeError|SyntaxError|TSError)\s*:|"
    r"\bTS\d{4}\s*:|Transform failed|Error transforming|Unexpected token)",
    re.I,
)
_COUPLED_ACTION_TIMEOUT_RE = re.compile(
    r"(?:locator\.(?:click|hover|fill|selectOption|check|press):.*(?:Test timeout of \d+ms exceeded|Timeout \d+ms exceeded)|Test timeout of \d+ms exceeded)",
    re.I,
)
_LOCATOR_ACTION_TIMEOUT_RE = re.compile(
    r"locator\.(?:click|hover|fill|selectOption|check|press|waitFor):.*(?:Test timeout of \d+ms exceeded|Timeout \d+ms exceeded)",
    re.I,
)
_SPEC_EXPECT_TIMEOUT_RE = re.compile(r"timeout\s*:\s*(\d+)")
STEP_K_MARKER = "__ABLATION_STEP_K_REACHED__"
_HTTP_5XX_RE = re.compile(
    r"(?:\bHTTP(?:/[\d.]+)?\s+5\d{2}\b|\bstatus(?:\s+code)?\s*[:=]?\s*5\d{2}\b|\b50[0234]\b\s*(?:Internal Server Error|Bad Gateway|Service Unavailable|Gateway Timeout))",
    re.I,
)
_RATE_LIMIT_OR_BOT_RE = re.compile(
    r"(?:\b429\b[^\n]*(?:too many requests|rate\s*limit)|too many requests|rate\s*limit|captcha|verify you are human|cloudflare|bot detection|access denied)",
    re.I,
)
_UNREACHABLE_HOST_RE = re.compile(
    r"(?:ENOTFOUND|ECONNREFUSED|ERR_NAME_NOT_RESOLVED|ERR_CONNECTION_REFUSED|ETIMEDOUT|EAI_AGAIN|net::ERR_)",
    re.I,
)
_AUTH_EXPIRY_OUTPUT_RE = re.compile(
    r"(?:\b401\s+Unauthorized\b|\b403\s+Forbidden\b|AUTH_SESSION_EXPIRED|\bstatus(?:\s+code)?\s*[:=]?\s*40[13]\b)",
    re.I,
)
_APP_REGRESSION_OUTPUT_RE = re.compile(
    r"(?:\[QA_APP_REGRESSION_5XX\]|Backend HTTP 5xx regression detected|same_origin_mutation_[A-Z]+_5\d{2})",
    re.I,
)
_MUTATION_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DOWNSTREAM_LOCATOR_TIMEOUT_RE = re.compile(
    r"(?:locator\.(?:click|hover|fill|selectOption|check|uncheck|press|waitFor):.*(?:Timeout \d+ms exceeded|Test timeout of \d+ms exceeded)|"
    r"waiting for (?:locator|getBy\w+)|strict mode violation|Test timeout of \d+ms exceeded)",
    re.I,
)


def compute_ablation_worker_timeout_ms(baseline_step_ms: float | None = None) -> int:
    """Bounded ablated worker timeout clamped to [3000ms, 8000ms] (default 6000ms if unmeasured)."""
    if baseline_step_ms is None or baseline_step_ms <= 0:
        return 6000
    return min(8000, max(3000, round(3 * float(baseline_step_ms))))


def compute_per_action_timeout_ms(baseline_step_ms: float | None = None) -> int:
    """M2 per-action timeout bounded to [5000ms, 20000ms] (default 8000ms if unmeasured)."""
    if baseline_step_ms is None or baseline_step_ms <= 0:
        return 8000
    return min(20000, max(5000, round(3 * float(baseline_step_ms))))


def compute_whole_worker_subprocess_timeout_ms(baseline_total_ms: float | None = None) -> int:
    """M2 whole-worker test timeout bounded to [15000ms, 60000ms] (default 30000ms if unmeasured)."""
    if baseline_total_ms is None or baseline_total_ms <= 0:
        return 30000
    return min(60000, max(15000, int(2.5 * float(baseline_total_ms))))


def compute_ablation_test_timeout_ms(spec_code: str) -> int:
    """Compute Playwright test timeout for ablation with headroom above any spec expect timeout."""
    max_expect_ms = max(
        (int(m.group(1)) for m in _SPEC_EXPECT_TIMEOUT_RE.finditer(spec_code or "")),
        default=0,
    )
    return max(45_000, max_expect_ms + 20_000)


def _normalized_origin(url: str | None) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(str(url))
        if not parsed.scheme or not parsed.hostname:
            return ""
        scheme = parsed.scheme.lower()
        port = parsed.port or (443 if scheme == "https" else (80 if scheme == "http" else 0))
        return f"{scheme}://{parsed.hostname.lower()}:{port}"
    except Exception:
        return ""


def _event_origin_class(ev: dict[str, Any], base_origin: str | None) -> str:
    oc = str(ev.get("origin_class") or "").strip()
    if oc:
        return oc
    base_norm = _normalized_origin(base_origin)
    req_norm = _normalized_origin(ev.get("url"))
    if base_norm and req_norm:
        return "same_origin" if base_norm == req_norm else "third_party"
    return ""


def _is_same_origin_5xx_event(ev: dict[str, Any], base_origin: str | None = None) -> bool:
    try:
        status = int(ev.get("status") or 0)
    except (TypeError, ValueError):
        return False
    if not (500 <= status <= 599):
        return False
    origin_cls = _event_origin_class(ev, base_origin)
    reason = str(ev.get("reason") or "")
    if origin_cls != "same_origin" and not (origin_cls == "" and reason.startswith("same_origin_")):
        return False
    method = str(ev.get("method") or "").upper()
    after_step_k = bool(ev.get("after_step_k", False))
    return after_step_k or method in _MUTATION_HTTP_METHODS or "same_origin_mutation" in reason


def classify_single_action_outcome(
    returncode: int,
    combined_output: str,
    *,
    normal_passed: bool = True,
    network_events: list[dict[str, Any]] | None = None,
    base_origin: str | None = None,
) -> tuple[str, str]:
    """
    Return `(classification, detailed_verdict)` for a `single_action` mutant:
      - `("killed", "KILLED_DIRECT")`         : direct expect() assertion failure
      - `("killed", "KILLED_COUPLED")`        : downstream locator/visibility timeout strictly AFTER STEP_K_MARKER on clean baseline
      - `("survived", "SURVIVED")`            : test still passed green
      - `("app_regression", "APP_REGRESSION")`: same-origin 5xx during/after user mutation (never masked as INFRA_ERROR)
      - `("errored", "INFRA_ERROR")`          : 429/CAPTCHA/DNS/pre-step-k timeout or auth expiry, page crash, compile crash, or dirty baseline
    """
    if not normal_passed:
        return "errored", "INFRA_ERROR"
    text = combined_output or ""
    events = [ev for ev in (network_events or []) if isinstance(ev, dict)]
    has_assertion_fail = bool(_ASSERTION_FAIL_RE.search(text))
    has_locator_action_timeout = bool(_LOCATOR_ACTION_TIMEOUT_RE.search(text))
    marker_reached = STEP_K_MARKER in text or any(bool(ev.get("after_step_k")) for ev in events)

    has_rate_limit_event = any(int(ev.get("status") or 0) == 429 for ev in events if str(ev.get("status") or "").isdigit())
    hard_infra = (
        has_rate_limit_event
        or bool(_RATE_LIMIT_OR_BOT_RE.search(text))
        or bool(_UNREACHABLE_HOST_RE.search(text))
        or bool(_COMPILE_OR_RUNTIME_CRASH_RE.search(text))
        or "page crashed" in text.lower()
        or any(
            tok in text.lower()
            for tok in (
                "browsertype.launch",
                "executable doesn't exist",
                "host system is missing dependencies",
                "no tests found",
                "cannot find module",
                "missing required external fixture env var:",
                "please run the following command to download new browsers",
                "target page, context or browser has been closed",
                "browser closed",
            )
        )
    )
    if hard_infra:
        return "errored", "INFRA_ERROR"

    has_pre_step_k_auth_event = any(
        _event_origin_class(ev, base_origin) == "same_origin"
        and str(ev.get("status") or "").isdigit()
        and int(ev.get("status") or 0) in (401, 403)
        and not bool(ev.get("after_step_k", False))
        for ev in events
    )
    if (has_pre_step_k_auth_event or (not marker_reached and _AUTH_EXPIRY_OUTPUT_RE.search(text))) and not has_assertion_fail:
        return "errored", "INFRA_ERROR"

    has_same_origin_5xx = any(_is_same_origin_5xx_event(ev, base_origin) for ev in events)
    if has_same_origin_5xx or _APP_REGRESSION_OUTPUT_RE.search(text):
        return "app_regression", "APP_REGRESSION"

    if returncode == 0:
        return "survived", "SURVIVED"

    if _INFRA_ERROR_RE.search(text) or _HTTP_5XX_RE.search(text):
        return "errored", "INFRA_ERROR"
    if has_assertion_fail and not has_locator_action_timeout:
        return "killed", "KILLED_DIRECT"
    if marker_reached and (_DOWNSTREAM_LOCATOR_TIMEOUT_RE.search(text) or _COUPLED_ACTION_TIMEOUT_RE.search(text)):
        return "killed", "KILLED_COUPLED"
    if not marker_reached:
        return "errored", "INFRA_ERROR"
    if any(tok in text for tok in ("expect(", "toBe", "toHave", "toContain", "toMatch")):
        return "killed", "KILLED_DIRECT"
    return "errored", "INFRA_ERROR"


def classify_ablation_outcome(returncode: int, combined_output: str) -> tuple[str, bool]:
    """Return (verdict, coupled_action_timeout) distinguishing genuine expect() timeouts from infra/crash/coupled errors."""
    if returncode == 0:
        return "SURVIVED", False
    if _INFRA_ERROR_RE.search(combined_output) or _COMPILE_OR_RUNTIME_CRASH_RE.search(combined_output):
        return "ERROR", False
    has_assertion_fail = bool(_ASSERTION_FAIL_RE.search(combined_output))
    has_locator_action_timeout = bool(_LOCATOR_ACTION_TIMEOUT_RE.search(combined_output))
    if has_assertion_fail and not has_locator_action_timeout:
        return "KILLED", False
    if _COUPLED_ACTION_TIMEOUT_RE.search(combined_output):
        return "ERROR", True
    if any(tok in combined_output for tok in ("expect(", "toBe", "toHave", "toContain", "toMatch")):
        return "KILLED", False
    return "ERROR", False
_DEST_URL_REGEX_RE = re.compile(r"toHaveURL\(\s*/((?:\\/|[^/\n])+)/[a-z]*\s*\)")
_DEST_URL_STR_RE = re.compile(r"toHaveURL\(\s*['\"]([^'\"]+)['\"]\s*\)")
_ASSERTION_FAIL_RE = re.compile(
    r"(?:expect\([^\n]+\)\.(?:not\.)?[a-zA-Z]+\([^\n]*\)|Error:\s*expect\([^\n]+)",
    re.I,
)


def _find_login_prefix_end(action_lines: list[str]) -> int:
    """
    DEPRECATED fallback for legacy fixtures without `storage_state_path` or `setup_boundary_steps`.
    Return the index *after* a leading login-setup prefix if one exists AND
    there is at least one state-mutating action after it; otherwise return 0.
    """
    _logger.warning("Using deprecated regex login prefix detection; prefer --storage-state or setup_boundary_steps.")
    saw_cred_fill = False
    for idx, line in enumerate(action_lines):
        if ".fill(" in line and _LOGIN_FILL_RE.search(line):
            saw_cred_fill = True
        elif saw_cred_fill and (".click(" in line or ".press(" in line) and _LOGIN_CLICK_RE.search(line):
            if idx + 1 < len(action_lines):
                return idx + 1
            return 0
    return 0


def _is_business_mutation_statement(stmt: str) -> bool:
    """Distinguish core business mutations from pure page/tab navigation clicks."""
    m = _ACTION_CALL_RE.match(stmt)
    if not m:
        return True
    method = (m.group("method") or "").strip()
    prop = (m.group("prop") or "").strip()
    if method in ("fill", "pressSequentially", "press", "check", "uncheck", "selectOption", "hover", "dragTo", "setInputFiles"):
        return True
    if method in ("click", "dblclick"):
        # Pure navigation links (e.g., productsLink, cartLink, viewCartLink, homeLink, completedLink) stay intact
        if _NAV_ONLY_PROP_RE.search(prop) and not re.search(r"(?:add|delete|remove|toggle|submit|finish|checkout|save|create)", prop, re.I):
            return False
        if _BUSINESS_CLICK_PROP_RE.search(prop):
            return True
    return True


def extract_observed_actions(pom_code: str, spec_code: str) -> list[dict[str, Any]]:
    """Extract ordered observed actions with step index, action type, and semantic target."""
    observed: list[dict[str, Any]] = []
    if pom_code and _POM_EXEC_METHOD_RE.search(pom_code):
        lines = pom_code.splitlines()
        in_exec = False
        cur_method = ""
        brace_depth = 0
        for line_no, line in enumerate(lines, start=1):
            if not in_exec:
                m_exec = _POM_EXEC_METHOD_RE.search(line)
                if m_exec:
                    in_exec = True
                    cur_method = m_exec.group(1)
                    brace_depth = line.count("{") - line.count("}")
                continue
            brace_depth += line.count("{") - line.count("}")
            m_act = _ACTION_CALL_RE.match(line)
            if m_act:
                observed.append({
                    "step_index": len(observed) + 1,
                    "method": cur_method,
                    "line": line_no,
                    "action_type": m_act.group("method"),
                    "semantic_target": m_act.group("prop") or m_act.group("page") or "page",
                    "statement": line.strip(),
                    "is_business_mutation": _is_business_mutation_statement(line),
                })
            if brace_depth <= 0:
                in_exec = False
                cur_method = ""
        if observed:
            return observed

    for line_no, line in enumerate(spec_code.splitlines(), start=1):
        stripped = line.strip()
        m_spec = _SPEC_ACTION_CALL_RE.match(line)
        if (
            m_spec
            and not stripped.startswith("await page.goto(")
            and "addInitScript" not in stripped
            and "clearCookies" not in stripped
        ):
            observed.append({
                "step_index": len(observed) + 1,
                "method": "spec",
                "line": line_no,
                "action_type": m_spec.group("method"),
                "semantic_target": m_spec.group("target").strip(),
                "statement": stripped,
                "is_business_mutation": True,
            })
    return observed


def ablate_workflow_actions(
    pom_code: str,
    spec_code: str,
    *,
    mode: str = "full_workflow",
    auth_boundary_mode: str = "legacy_regex",
    setup_boundary_steps: int = 0,
) -> tuple[str, str, list[str]]:
    """
    Comment out primary state-mutating action steps in `pom_code` (inside
    `executeWorkflow()` / `executeStepN()`) or, if absent, directly in `spec_code`,
    while keeping `page.goto(...)` and any leading login setup intact.

    When `mode == "business_action"`, neutralizes core business mutations while
    keeping pure navigation clicks intact.

    Returns `(ablated_pom_code, ablated_spec_code, ablated_lines)`.
    """
    ablated_lines: list[str] = []

    if pom_code and _POM_EXEC_METHOD_RE.search(pom_code):
        lines = pom_code.splitlines()
        in_exec = False
        brace_depth = 0
        exec_action_indices: list[tuple[int, str]] = []

        for i, line in enumerate(lines):
            if not in_exec and _POM_EXEC_METHOD_RE.search(line):
                in_exec = True
                brace_depth = line.count("{") - line.count("}")
                continue
            if in_exec:
                brace_depth += line.count("{") - line.count("}")
                if _ACTION_CALL_RE.match(line):
                    exec_action_indices.append((i, line))
                if brace_depth <= 0:
                    in_exec = False

        if exec_action_indices:
            if auth_boundary_mode == "storage_state":
                prefix_end = max(0, min(setup_boundary_steps, max(0, len(exec_action_indices) - 1)))
            elif auth_boundary_mode == "explicit_steps" and setup_boundary_steps > 0:
                prefix_end = min(setup_boundary_steps, max(0, len(exec_action_indices) - 1))
            else:
                prefix_end = _find_login_prefix_end([txt for _, txt in exec_action_indices])
            candidates = exec_action_indices[prefix_end:]
            if mode == "business_action":
                targets = [(idx, orig) for idx, orig in candidates if _is_business_mutation_statement(orig)]
            else:
                targets = candidates
            new_lines = list(lines)
            for idx, orig in targets:
                indent = orig[: len(orig) - len(orig.lstrip())]
                new_lines[idx] = f"{indent}// [ABLATED] {orig.lstrip()}"
                ablated_lines.append(orig.strip())
            return "\n".join(new_lines) + ("\n" if pom_code.endswith("\n") else ""), spec_code, ablated_lines

    # Fallback: ablate action calls directly inside spec_code (preserving page.goto)
    spec_lines = spec_code.splitlines()
    new_spec_lines: list[str] = []
    for line in spec_lines:
        stripped = line.strip()
        if (
            _SPEC_ACTION_CALL_RE.match(line)
            and not stripped.startswith("await page.goto(")
            and "addInitScript" not in stripped
            and "clearCookies" not in stripped
        ):
            if mode == "business_action" and _NAV_ONLY_PROP_RE.search(stripped) and ".click(" in stripped:
                new_spec_lines.append(line)
                continue
            indent = line[: len(line) - len(line.lstrip())]
            new_spec_lines.append(f"{indent}// [ABLATED] {line.lstrip()}")
            ablated_lines.append(stripped)
        else:
            new_spec_lines.append(line)
    return pom_code, "\n".join(new_spec_lines) + ("\n" if spec_code.endswith("\n") else ""), ablated_lines


def extract_destination_url_path(spec_code: str) -> str:
    """Extract an observable destination path from a toHaveURL(...) assertion in spec_code."""
    m_re = _DEST_URL_REGEX_RE.search(spec_code or "")
    if m_re:
        raw = m_re.group(1).replace(r"\/", "/").replace(r"\-", "-").replace(r"\.", ".").strip("^$")
        if raw.startswith("/"):
            return raw
    m_str = _DEST_URL_STR_RE.search(spec_code or "")
    if m_str:
        return m_str.group(1).strip()
    return ""


def build_destination_routed_business_mutant(pom_code: str, spec_code: str, dest_path: str) -> tuple[str, str, list[str]]:
    """In business_action mode, route directly to `dest_path` when a trailing modal-gated nav link was blocked by neutralized business mutations."""
    ablated_pom, ablated_spec, ablated_lines = ablate_workflow_actions(pom_code, spec_code, mode="business_action")
    if not dest_path or not ablated_pom or not _POM_EXEC_METHOD_RE.search(ablated_pom):
        return ablated_pom, ablated_spec, ablated_lines

    lines = ablated_pom.splitlines()
    last_ablated_idx = -1
    for i, ln in enumerate(lines):
        if "// [ABLATED]" in ln:
            last_ablated_idx = i
    if last_ablated_idx < 0:
        return ablated_pom, ablated_spec, ablated_lines

    replaced_nav = False
    for i in range(last_ablated_idx + 1, len(lines)):
        if _ACTION_CALL_RE.match(lines[i]) and not _is_business_mutation_statement(lines[i]):
            indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
            lines[i] = f"{indent}await this.page.goto(new URL({dest_path!r}, this.page.url()).toString()); // [ABLATED_DEST_ROUTE]"
            replaced_nav = True
            break
    if not replaced_nav:
        return ablated_pom, ablated_spec, ablated_lines
    return "\n".join(lines) + ("\n" if pom_code.endswith("\n") else ""), ablated_spec, ablated_lines


def extract_expect_lines(spec_code: str) -> list[str]:
    """Return all verbatim `expect(...)` lines from a Playwright spec."""
    return [line.strip() for line in spec_code.splitlines() if "expect(" in line]


def extract_failed_assertion(output: str) -> str:
    """Extract the failing Playwright assertion or condition from combined test output."""
    if not output:
        return ""
    clean = re.sub(r"\x1b\[[0-9;]*m", "", output)
    m = _ASSERTION_FAIL_RE.search(clean)
    if m:
        return m.group(0).strip()[:240]
    for ln in clean.splitlines():
        s = ln.strip()
        if any(k in s for k in ("Error:", "Expected:", "Received:", "locator.", "strict mode violation")):
            return s[:240]
    return ""


def _append_state_capture_hook(
    spec_code: str,
    out_file: Path,
    network_out_file: Path | None = None,
) -> str:
    """Append beforeEach/afterEach hooks capturing network/console telemetry unconditionally and final state on pass."""
    has_fs = bool(re.search(r"import\s+.*\bfs\b.*from\s+['\"](?:node:)?fs['\"]", spec_code))
    prefix = "" if has_fs else "import * as __ablationFs from 'node:fs';\n"
    fs_ident = "fs" if has_fs else "__ablationFs"
    out_literal = json.dumps(str(out_file.resolve()))
    net_file = network_out_file or out_file.with_name("ablated_network_events.json")
    net_literal = json.dumps(str(net_file.resolve()))
    hook = (
        f"\n\nlet __ablationAfterStepK = false;\n"
        f"let __ablationBaseOrigin = '';\n"
        f"const __ablationNetEvents: Array<{{ method: string; url: string; status: number; origin_class: string; after_step_k: boolean }}> = [];\n"
        f"let __ablationOnResponse: ((res: any) => void) | null = null;\n"
        f"let __ablationOnConsole: ((msg: any) => void) | null = null;\n"
        f"let __ablationOrigLog: ((...args: any[]) => void) | null = null;\n\n"
        f"test.beforeEach(async ({{ page }}) => {{\n"
        f"  __ablationAfterStepK = false;\n"
        f"  __ablationNetEvents.length = 0;\n"
        f"  try {{\n"
        f"    const envBase = process.env.PLAYWRIGHT_BASE_URL || process.env.BASE_URL || '';\n"
        f"    __ablationBaseOrigin = envBase ? new URL(envBase).origin : '';\n"
        f"  }} catch {{ __ablationBaseOrigin = ''; }}\n"
        f"  __ablationOrigLog = console.log;\n"
        f"  console.log = (...args: any[]) => {{\n"
        f"    try {{\n"
        f"      if (args.some((a) => String(a).includes({json.dumps(STEP_K_MARKER)}))) {{\n"
        f"        __ablationAfterStepK = true;\n"
        f"      }}\n"
        f"    }} catch {{}}\n"
        f"    if (__ablationOrigLog) __ablationOrigLog.apply(console, args);\n"
        f"  }};\n"
        f"  __ablationOnConsole = (msg: any) => {{\n"
        f"    try {{\n"
        f"      if (String(msg?.text?.() || '').includes({json.dumps(STEP_K_MARKER)})) {{\n"
        f"        __ablationAfterStepK = true;\n"
        f"      }}\n"
        f"    }} catch {{}}\n"
        f"  }};\n"
        f"  __ablationOnResponse = (res: any) => {{\n"
        f"    try {{\n"
        f"      const status = Number(res.status());\n"
        f"      if (status < 400) return;\n"
        f"      const reqUrl = String(res.url() || '');\n"
        f"      let reqOrigin = '';\n"
        f"      try {{ reqOrigin = new URL(reqUrl).origin; }} catch {{}}\n"
        f"      let pageOrigin = __ablationBaseOrigin;\n"
        f"      try {{\n"
        f"        const cur = page.url();\n"
        f"        if (cur && cur.startsWith('http')) pageOrigin = new URL(cur).origin;\n"
        f"      }} catch {{}}\n"
        f"      if (!pageOrigin && reqOrigin) pageOrigin = reqOrigin;\n"
        f"      const origin_class = (pageOrigin && reqOrigin === pageOrigin) ? 'same_origin' : 'third_party';\n"
        f"      if (origin_class === 'same_origin' && __ablationNetEvents.length < 100) {{\n"
        f"        __ablationNetEvents.push({{\n"
        f"          method: String(res.request().method() || 'GET').toUpperCase(),\n"
        f"          url: reqUrl.slice(0, 500),\n"
        f"          status,\n"
        f"          origin_class,\n"
        f"          after_step_k: __ablationAfterStepK,\n"
        f"        }});\n"
        f"      }}\n"
        f"    }} catch {{}}\n"
        f"  }};\n"
        f"  page.on('console', __ablationOnConsole);\n"
        f"  page.on('response', __ablationOnResponse);\n"
        f"}});\n\n"
        f"test.afterEach(async ({{ page }}, testInfo) => {{\n"
        f"  try {{\n"
        f"    if (__ablationOnResponse) page.off('response', __ablationOnResponse);\n"
        f"    if (__ablationOnConsole) page.off('console', __ablationOnConsole);\n"
        f"    if (__ablationOrigLog) console.log = __ablationOrigLog;\n"
        f"  }} catch {{}}\n"
        f"  try {{\n"
        f"    {fs_ident}.writeFileSync({net_literal}, JSON.stringify(__ablationNetEvents), 'utf8');\n"
        f"  }} catch {{}}\n"
        f"  if (testInfo.status !== 'passed') return;\n"
        f"  try {{\n"
        f"    const aria_snapshot = await page.locator('body').ariaSnapshot().catch(() => '');\n"
        f"    const input_states = await page.evaluate(() => {{\n"
        f"      const out: Record<string, any> = {{}};\n"
        f"      const els = document.querySelectorAll('input, textarea, select');\n"
        f"      let i = 0;\n"
        f"      for (const el of Array.from(els)) {{\n"
        f"        const h = el as HTMLInputElement;\n"
        f"        const r = h.getBoundingClientRect();\n"
        f"        if (r.width <= 0 || r.height <= 0) continue;\n"
        f"        const key = h.getAttribute('aria-label') || h.name || h.id || h.placeholder || ('input_' + i++);\n"
        f"        out[key] = {{ value: h.value || '', checked: Boolean((h as any).checked), role: h.tagName.toLowerCase() }};\n"
        f"      }}\n"
        f"      return out;\n"
        f"    }}).catch(() => ({{}}));\n"
        f"    {fs_ident}.writeFileSync({out_literal}, JSON.stringify({{ url: page.url(), aria_snapshot, input_states }}), 'utf8');\n"
        f"  }} catch {{}}\n"
        f"}});\n"
    )
    return prefix + spec_code + hook


def _read_ablated_observation(out_file: Path) -> dict[str, Any] | None:
    if not out_file.exists():
        return None
    try:
        data = json.loads(out_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _read_ablated_network_events(net_file: Path) -> list[dict[str, Any]]:
    if not net_file.exists():
        return []
    try:
        data = json.loads(net_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [ev for ev in data if isinstance(ev, dict)]
    except Exception:
        pass
    return []


def run_lifecycle_hook(
    cmd: str,
    *,
    env: dict[str, str],
    cwd: Path,
    timeout_seconds: int = 60,
    hook_lock: threading.Lock | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a setup/teardown shell hook with the run's isolated environment."""
    def _exec() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            shell=True,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )

    if hook_lock is not None:
        with hook_lock:
            return _exec()
    return _exec()


def _execute_single_ablation(
    spec_path: Path,
    pom_path: Path | None,
    ablated_pom: str,
    ablated_spec: str,
    ablated_lines: list[str],
    expect_lines: list[str],
    mode: str,
    env_extra: dict[str, str] | None,
    timeout_seconds: int,
    *,
    storage_state_path: str | None = None,
    run_id: str | None = None,
    setup_cmd: str | None = None,
    teardown_cmd: str | None = None,
    hook_lock: threading.Lock | None = None,
    baseline_step_ms: float | None = None,
    baseline_total_ms: float | None = None,
    extra_http_headers: dict[str, str] | None = None,
    normal_passed: bool = True,
) -> dict[str, Any]:
    repo_root = Path(__file__).resolve().parents[1]
    stage_root = repo_root / "qa-artifacts" / f".ablation_stage_{uuid.uuid4().hex[:10]}"
    stage_root.mkdir(parents=True, exist_ok=True)
    resolved_run_id = run_id or f"ablation-{int(time.time() * 1000)}-{mode}-{uuid.uuid4().hex[:4]}"
    setup_ran = False
    teardown_ran = False
    teardown_exit_code: int | None = None
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    env["ABLATION_RUN_ID"] = resolved_run_id
    if storage_state_path:
        env["PLAYWRIGHT_STORAGE_STATE"] = str(Path(storage_state_path).resolve())
    if extra_http_headers:
        env["EXTRA_HTTP_HEADERS"] = json.dumps(extra_http_headers)
    env.setdefault("NODE_PATH", str(repo_root / "node_modules"))
    net_events_file = stage_root / "ablated_network_events.json"
    exec_result: dict[str, Any] | None = None
    effective_subproc_timeout = timeout_seconds
    try:
        if spec_path.parent.name == "tests":
            output_src = spec_path.parent.parent
            output_dst = stage_root / "output"
            shutil.copytree(
                output_src,
                output_dst,
                ignore=shutil.ignore_patterns("test-results", "logs", "*.webm", "*.zip", "*.png"),
            )
            staged_spec = output_dst / "tests" / spec_path.name
            staged_spec.write_text(
                _append_state_capture_hook(
                    ablated_spec,
                    stage_root / "ablated_final_state.json",
                    network_out_file=net_events_file,
                ),
                encoding="utf-8",
            )
            if pom_path and pom_path.parent.name == "pages":
                staged_pom = output_dst / "pages" / pom_path.name
                staged_pom.write_text(ablated_pom, encoding="utf-8")
        else:
            staged_spec = stage_root / spec_path.name
            staged_spec.write_text(
                _append_state_capture_hook(
                    ablated_spec,
                    stage_root / "ablated_final_state.json",
                    network_out_file=net_events_file,
                ),
                encoding="utf-8",
            )
            if pom_path:
                staged_pom = stage_root / pom_path.name
                staged_pom.write_text(ablated_pom, encoding="utf-8")

        cfg_file = stage_root / "playwright.ablation.config.mjs"
        test_dir_rel = "output/tests" if spec_path.parent.name == "tests" else "."
        spec_expect_ms = max(
            (int(m.group(1)) for m in _SPEC_EXPECT_TIMEOUT_RE.finditer(ablated_spec or "")),
            default=0,
        )
        if baseline_total_ms is not None:
            per_action_ms = compute_per_action_timeout_ms(baseline_step_ms)
            whole_worker_ms = compute_whole_worker_subprocess_timeout_ms(baseline_total_ms)
            worker_timeout_ms = per_action_ms
            effective_expect_ms = max(per_action_ms, spec_expect_ms)
            abl_test_timeout_ms = max(whole_worker_ms, effective_expect_ms + 8_000, per_action_ms * 3)
            effective_subproc_timeout = max(15, math.ceil(abl_test_timeout_ms / 1000.0) + 10)
        else:
            worker_timeout_ms = compute_ablation_worker_timeout_ms(baseline_step_ms)
            effective_expect_ms = max(worker_timeout_ms, spec_expect_ms)
            abl_test_timeout_ms = max(worker_timeout_ms * 3, effective_expect_ms + 8_000)
            effective_subproc_timeout = max(15, min(timeout_seconds, int(abl_test_timeout_ms / 1000) + 15))

        use_parts = [
            "headless: true",
            f"actionTimeout: {worker_timeout_ms}",
            "baseURL: process.env.PLAYWRIGHT_BASE_URL || process.env.BASE_URL || undefined",
        ]
        if storage_state_path:
            ss_literal = json.dumps(str(Path(storage_state_path).resolve()))
            use_parts.append(f"storageState: process.env.PLAYWRIGHT_STORAGE_STATE || {ss_literal}")
        if extra_http_headers:
            use_parts.append(f"extraHTTPHeaders: {json.dumps(extra_http_headers)}")
        use_opts = "{ " + ", ".join(use_parts) + " }"
        cfg_file.write_text(
            f"import {{ defineConfig }} from '@playwright/test';\n"
            f"export default defineConfig({{\n"
            f"  testDir: {test_dir_rel!r},\n"
            f"  timeout: {abl_test_timeout_ms},\n"
            f"  expect: {{ timeout: {effective_expect_ms} }},\n"
            f"  use: {use_opts},\n"
            f"}});\n",
            encoding="utf-8",
        )

        if setup_cmd:
            setup_ran = True
            setup_proc = run_lifecycle_hook(setup_cmd, env=env, cwd=repo_root, hook_lock=hook_lock)
            if setup_proc.returncode != 0:
                setup_err = (setup_proc.stdout + "\n" + setup_proc.stderr).strip()
                exec_result = {
                    "verdict": "ERROR",
                    "ablation_mode": mode,
                    "normal_run": "PASS",
                    "ablated_run": "ERROR (SETUP_CMD_FAILED)",
                    "ablated_lines": ablated_lines,
                    "expect_lines": expect_lines,
                    "failed_assertion_or_condition": f"setup_cmd exited {setup_proc.returncode}: {setup_err[-200:]}",
                    "workflow_related_failure": False,
                    "infra_error_excluded": True,
                    "coupled_action_timeout": False,
                    "returncode": setup_proc.returncode,
                    "output": f"setup_cmd failed ({setup_proc.returncode}): {setup_err[-1000:]}",
                    "run_id": resolved_run_id,
                    "setup_ran": setup_ran,
                }
        if exec_result is None:
            npx_bin = "npx.cmd" if sys.platform == "win32" else "npx"
            cmd = [
                npx_bin,
                "playwright",
                "test",
                staged_spec.name,
                f"--config={cfg_file}",
                "--reporter=line",
                "--retries=0",
            ]
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=effective_subproc_timeout,
            )
            combined_output = (proc.stdout + "\n" + proc.stderr).strip()
            ablated_passed = proc.returncode == 0
            abl_network_events = _read_ablated_network_events(net_events_file)
            base_origin = env.get("PLAYWRIGHT_BASE_URL") or env.get("BASE_URL") or None
            if mode == "single_action":
                sa_cls, sa_detailed = classify_single_action_outcome(
                    proc.returncode,
                    combined_output,
                    normal_passed=normal_passed,
                    network_events=abl_network_events or None,
                    base_origin=base_origin,
                )
                failed_cond = "" if ablated_passed else extract_failed_assertion(combined_output)
                is_killed = sa_cls == "killed"
                is_app_reg = sa_cls == "app_regression"
                is_err = sa_cls == "errored"
                verdict_str = (
                    "KILLED"
                    if is_killed
                    else ("APP_REGRESSION" if is_app_reg else ("SURVIVED" if sa_cls == "survived" else "ERROR"))
                )
                abl_run_str = (
                    "FAIL (APP_REGRESSION)"
                    if is_app_reg
                    else ("PASS" if ablated_passed else ("FAIL" if is_killed else "ERROR (INFRA_ERROR)"))
                )
                exec_result = {
                    "verdict": verdict_str,
                    "detailed_verdict": sa_detailed,
                    "classification": sa_cls,
                    "ablation_mode": mode,
                    "normal_run": "PASS" if normal_passed else "FAIL",
                    "ablated_run": abl_run_str,
                    "ablated_lines": ablated_lines,
                    "expect_lines": expect_lines,
                    "failed_assertion_or_condition": failed_cond or (combined_output[-240:] if (is_err or is_app_reg) else ""),
                    "workflow_related_failure": is_killed,
                    "infra_error_excluded": is_err,
                    "coupled_action_timeout": sa_detailed == "KILLED_COUPLED",
                    "returncode": proc.returncode,
                    "output": combined_output[-1000:],
                    "run_id": resolved_run_id,
                    "setup_ran": setup_ran,
                    "worker_timeout_ms": worker_timeout_ms,
                }
                if abl_network_events:
                    exec_result["network_events"] = abl_network_events
                if sa_cls == "survived":
                    _ab_obs = _read_ablated_observation(stage_root / "ablated_final_state.json")
                    if _ab_obs is not None:
                        exec_result["ablated_observation"] = _ab_obs
            else:
                has_app_reg = any(_is_same_origin_5xx_event(ev, base_origin) for ev in abl_network_events) or bool(
                    _APP_REGRESSION_OUTPUT_RE.search(combined_output)
                )
                if has_app_reg:
                    failed_cond = extract_failed_assertion(combined_output) or "Same-origin HTTP 5xx regression detected"
                    exec_result = {
                        "verdict": "APP_REGRESSION",
                        "ablation_mode": mode,
                        "normal_run": "PASS",
                        "ablated_run": "FAIL (APP_REGRESSION)",
                        "ablated_lines": ablated_lines,
                        "expect_lines": expect_lines,
                        "failed_assertion_or_condition": failed_cond,
                        "workflow_related_failure": False,
                        "infra_error_excluded": False,
                        "coupled_action_timeout": False,
                        "returncode": proc.returncode,
                        "output": combined_output[-1000:],
                        "run_id": resolved_run_id,
                        "setup_ran": setup_ran,
                        "worker_timeout_ms": worker_timeout_ms,
                    }
                    if abl_network_events:
                        exec_result["network_events"] = abl_network_events
                else:
                    infra_error = (not ablated_passed) and bool(
                        _INFRA_ERROR_RE.search(combined_output)
                        or _RATE_LIMIT_OR_BOT_RE.search(combined_output)
                        or _UNREACHABLE_HOST_RE.search(combined_output)
                    )
                    crash_error = (not ablated_passed) and bool(_COMPILE_OR_RUNTIME_CRASH_RE.search(combined_output))
                    verdict, coupled_timeout = classify_ablation_outcome(proc.returncode, combined_output)
                    failed_cond = "" if ablated_passed else extract_failed_assertion(combined_output)
                    workflow_failure = verdict == "KILLED"

                    if infra_error or crash_error or coupled_timeout:
                        err_label = (
                            "ERROR (COUPLED_ACTION_TIMEOUT)"
                            if coupled_timeout
                            else ("ERROR (COMPILE_OR_RUNTIME_CRASH)" if crash_error else "ERROR (INFRA_FAILURE)")
                        )
                        exec_result = {
                            "verdict": "ERROR",
                            "ablation_mode": mode,
                            "normal_run": "PASS",
                            "ablated_run": err_label,
                            "ablated_lines": ablated_lines,
                            "expect_lines": expect_lines,
                            "failed_assertion_or_condition": failed_cond or combined_output[-240:],
                            "workflow_related_failure": False,
                            "infra_error_excluded": True,
                            "coupled_action_timeout": coupled_timeout,
                            "returncode": proc.returncode,
                            "output": f"{err_label} during ablated run: {combined_output[-1000:]}",
                            "run_id": resolved_run_id,
                            "setup_ran": setup_ran,
                            "worker_timeout_ms": worker_timeout_ms,
                        }
                    else:
                        res_dict = {
                            "verdict": verdict,
                            "ablation_mode": mode,
                            "normal_run": "PASS",
                            "ablated_run": "PASS" if ablated_passed else "FAIL",
                            "ablated_lines": ablated_lines,
                            "expect_lines": expect_lines,
                            "failed_assertion_or_condition": failed_cond,
                            "workflow_related_failure": workflow_failure,
                            "infra_error_excluded": False,
                            "coupled_action_timeout": False,
                            "returncode": proc.returncode,
                            "output": combined_output[-1000:],
                            "run_id": resolved_run_id,
                            "setup_ran": setup_ran,
                            "worker_timeout_ms": worker_timeout_ms,
                        }
                        if ablated_passed:
                            _ab_obs = _read_ablated_observation(stage_root / "ablated_final_state.json")
                            if _ab_obs is not None:
                                res_dict["ablated_observation"] = _ab_obs
                        exec_result = res_dict
    except subprocess.TimeoutExpired:
        exec_result = {
            "verdict": "ERROR",
            "ablation_mode": mode,
            "normal_run": "PASS",
            "ablated_run": "ERROR (TIMEOUT)",
            "ablated_lines": ablated_lines,
            "expect_lines": expect_lines,
            "failed_assertion_or_condition": f"Timeout after {effective_subproc_timeout}s",
            "workflow_related_failure": False,
            "infra_error_excluded": True,
            "returncode": 124,
            "output": f"Ablated run timed out after {effective_subproc_timeout}s.",
            "run_id": resolved_run_id,
            "setup_ran": setup_ran,
        }
    finally:
        if teardown_cmd:
            teardown_ran = True
            try:
                td_proc = run_lifecycle_hook(teardown_cmd, env=env, cwd=repo_root, hook_lock=hook_lock)
                teardown_exit_code = td_proc.returncode
            except Exception as td_err:
                _logger.warning("ablation_teardown_failed", extra={"error": str(td_err)})
                teardown_exit_code = 1
        if exec_result is not None:
            exec_result["teardown_ran"] = teardown_ran
            exec_result["teardown_exit_code"] = teardown_exit_code
            exec_result["stage_root"] = str(stage_root)
        shutil.rmtree(stage_root, ignore_errors=True)
    return exec_result


def ablate_test_plan_ir(
    plan: Any,
    *,
    mode: str = "full_workflow",
    dest_path: str = "",
) -> tuple[Any, list[str]]:
    """
    IR-level ablation (v1.2 Step 2): mark target ActionStepIR entries `ablated=True`
    without deleting steps or altering PomMethodIR parameter signatures.
    """
    from schemas.test_plan_ir import ActionKind, ActionRole, ActionStepIR

    mutated = plan.model_copy(deep=True)
    ablated_descriptions: list[str] = []
    last_ablated_pos: tuple[int, int] | None = None

    for m_idx, method in enumerate(mutated.methods):
        for s_idx, step in enumerate(method.steps):
            role = step.action_role
            if role in (ActionRole.LOGIN_SETUP, ActionRole.SCAFFOLDING) or getattr(step, "is_verified_noop", False):
                continue
            should_ablate = (
                role in (ActionRole.BUSINESS_MUTATION, ActionRole.NAVIGATION)
                if mode == "full_workflow"
                else role == ActionRole.BUSINESS_MUTATION
            )
            if should_ablate:
                step.ablated = True
                last_ablated_pos = (m_idx, s_idx)
                ablated_descriptions.append(
                    f"{method.method_name}: {step.kind.value}({step.target_property or 'page'})"
                )

    if mode == "business_action" and dest_path and last_ablated_pos is not None:
        replaced = False
        for m_idx, method in enumerate(mutated.methods):
            for s_idx, step in enumerate(method.steps):
                if (m_idx, s_idx) <= last_ablated_pos:
                    continue
                if step.action_role == ActionRole.NAVIGATION and not step.ablated:
                    method.steps[s_idx] = ActionStepIR(
                        kind=ActionKind.NAVIGATE_TO_DEST,
                        target_property="",
                        route_url=dest_path,
                        action_role=ActionRole.NAVIGATION,
                        ablated=False,
                    )
                    replaced = True
                    break
            if replaced:
                break

    return mutated, ablated_descriptions


def _emit_ablated_pom_from_ir(plan: Any) -> str:
    """Re-emit Page Object TypeScript deterministically from an ablated TestPlanIR."""
    from utils.ir_compiler import emit_test_plan_to_files

    with tempfile.TemporaryDirectory() as td:
        tmp_pom = Path(td) / "ablatedPage.ts"
        tmp_spec = Path(td) / "ablated.spec.ts"
        emit_test_plan_to_files(plan, str(tmp_pom), str(tmp_spec))
        return tmp_pom.read_text(encoding="utf-8")


def generate_single_action_mutants(
    pom_code: str,
    spec_code: str,
    *,
    loaded_plan: Any = None,
    auth_boundary_mode: str = "legacy_regex",
    setup_boundary_steps: int = 0,
    max_mutations: int | None = None,
) -> list[dict[str, Any]]:
    """Generate one isolated mutant per ablatable business action past the explicit auth boundary."""
    mutants: list[dict[str, Any]] = []

    if loaded_plan is not None:
        from schemas.test_plan_ir import ActionRole

        step_counter = 0
        business_entries: list[tuple[int, int, int, Any, Any]] = []
        nav_entries: list[tuple[int, int, int, Any, Any]] = []
        for m_idx, method in enumerate(loaded_plan.methods):
            for s_idx, step in enumerate(method.steps):
                step_counter += 1
                if step_counter <= setup_boundary_steps:
                    continue
                if step.action_role in (ActionRole.LOGIN_SETUP, ActionRole.SCAFFOLDING) or getattr(step, "is_verified_noop", False):
                    continue
                if step.action_role == ActionRole.NAVIGATION:
                    nav_entries.append((step_counter, m_idx, s_idx, method, step))
                else:
                    business_entries.append((step_counter, m_idx, s_idx, method, step))

        selected_entries = business_entries or nav_entries
        for step_pos, m_idx, s_idx, method, step in selected_entries:
            mutated_plan = loaded_plan.model_copy(deep=True)
            mutated_plan.methods[m_idx].steps[s_idx].ablated = True
            abl_pom = _emit_ablated_pom_from_ir(mutated_plan)
            if STEP_K_MARKER not in abl_pom:
                abl_pom = re.sub(
                    r"([ \t]*)(//\s*\[ABLATED\][^\n]*)",
                    rf"\1console.log('{STEP_K_MARKER}'); \2",
                    abl_pom,
                    count=1,
                )
            mutants.append(
                {
                    "mutation_id": f"M{len(mutants) + 1}",
                    "step_index": step_pos,
                    "action_kind": step.kind.value,
                    "target_property": step.target_property or "page",
                    "action_role": step.action_role.value,
                    "line_number": step_pos,
                    "ablated_pom": abl_pom,
                    "ablated_spec": spec_code,
                    "ablated_line": f"{method.method_name}: {step.kind.value}({step.target_property or 'page'})",
                }
            )
            if max_mutations is not None and len(mutants) >= max_mutations:
                return mutants
        return mutants

    # Fallback: comment out one action line at a time in POM (or spec_code) past auth boundary
    if pom_code and _POM_EXEC_METHOD_RE.search(pom_code):
        lines = pom_code.splitlines()
        in_exec = False
        brace_depth = 0
        exec_action_indices: list[tuple[int, str]] = []
        for i, line in enumerate(lines):
            if not in_exec and _POM_EXEC_METHOD_RE.search(line):
                in_exec = True
                brace_depth = line.count("{") - line.count("}")
                continue
            if in_exec:
                brace_depth += line.count("{") - line.count("}")
                if _ACTION_CALL_RE.match(line):
                    exec_action_indices.append((i, line))
                if brace_depth <= 0:
                    in_exec = False

        if exec_action_indices:
            if auth_boundary_mode == "storage_state":
                prefix_end = max(0, min(setup_boundary_steps, max(0, len(exec_action_indices) - 1)))
            elif auth_boundary_mode == "explicit_steps" and setup_boundary_steps > 0:
                prefix_end = min(setup_boundary_steps, max(0, len(exec_action_indices) - 1))
            else:
                prefix_end = _find_login_prefix_end([txt for _, txt in exec_action_indices])

            post_prefix_actions = list(enumerate(exec_action_indices[prefix_end:], start=prefix_end + 1))
            business_candidates = [
                (step_pos, line_idx, orig, "business_mutation")
                for step_pos, (line_idx, orig) in post_prefix_actions
                if _is_business_mutation_statement(orig)
            ]
            # Fallback for read-only navigation workflows: if zero business-mutation statements exist,
            # ablate the workflow's interactive navigation/link clicks instead of failing with 0 mutants.
            selected_candidates = business_candidates or [
                (step_pos, line_idx, orig, "navigation_fallback")
                for step_pos, (line_idx, orig) in post_prefix_actions
            ]
            for step_pos, line_idx, orig, action_role in selected_candidates:
                m_act = _ACTION_CALL_RE.match(orig)
                new_lines = list(lines)
                indent = orig[: len(orig) - len(orig.lstrip())]
                new_lines[line_idx] = f"{indent}console.log('{STEP_K_MARKER}'); // [ABLATED] {orig.lstrip()}"
                mutated_pom = "\n".join(new_lines) + ("\n" if pom_code.endswith("\n") else "")
                mutants.append(
                    {
                        "mutation_id": f"M{len(mutants) + 1}",
                        "step_index": step_pos,
                        "action_kind": (m_act.group("method") if m_act else "action"),
                        "target_property": (m_act.group("prop") or m_act.group("page") or "page") if m_act else "page",
                        "action_role": action_role,
                        "line_number": line_idx + 1,
                        "ablated_pom": mutated_pom,
                        "ablated_spec": spec_code,
                        "ablated_line": orig.strip(),
                    }
                )
                if max_mutations is not None and len(mutants) >= max_mutations:
                    return mutants
            return mutants

    spec_lines = spec_code.splitlines()
    action_positions: list[tuple[int, str]] = []
    for idx, line in enumerate(spec_lines):
        stripped = line.strip()
        if (
            _SPEC_ACTION_CALL_RE.match(line)
            and not stripped.startswith("await page.goto(")
            and "addInitScript" not in stripped
            and "clearCookies" not in stripped
        ):
            action_positions.append((idx, line))

    start_pos = max(0, min(setup_boundary_steps, len(action_positions)))
    for step_pos, (line_idx, orig) in enumerate(action_positions[start_pos:], start=start_pos + 1):
        m_spec = _SPEC_ACTION_CALL_RE.match(orig)
        new_lines = list(spec_lines)
        indent = orig[: len(orig) - len(orig.lstrip())]
        new_lines[line_idx] = f"{indent}console.log('{STEP_K_MARKER}'); // [ABLATED] {orig.lstrip()}"
        mutated_spec = "\n".join(new_lines) + ("\n" if spec_code.endswith("\n") else "")
        mutants.append(
            {
                "mutation_id": f"M{len(mutants) + 1}",
                "step_index": step_pos,
                "action_kind": (m_spec.group("method") if m_spec else "action"),
                "target_property": (m_spec.group("target").strip() if m_spec else "page"),
                "action_role": "business_mutation",
                "line_number": line_idx + 1,
                "ablated_pom": pom_code,
                "ablated_spec": mutated_spec,
                "ablated_line": orig.strip(),
            }
        )
        if max_mutations is not None and len(mutants) >= max_mutations:
            break
    return mutants


def run_baseline_with_retries(
    spec_path: Path,
    *,
    run_fn,
    flaky_retries: int = 0,
    run_id_prefix: str = "baseline",
    setup_cmd: str | None = None,
    teardown_cmd: str | None = None,
    quarantine_file: Path | str | None = None,
    storage_state_path: str | None = None,
    auth_state: str | None = None,
) -> dict[str, Any]:
    """Run a baseline execution with optional bounded retries and flakiness quarantine persistence."""
    from validators.failure_triage import classify_failure, record_quarantine_entry

    repo_root = Path(__file__).resolve().parents[1]
    max_attempts = 1 + max(0, int(flaky_retries))
    attempts = 0
    first_failure_category: str | None = None
    last_res: dict[str, Any] = {}
    quarantined_specs: list[dict[str, Any]] = []

    for attempt_idx in range(max_attempts):
        attempts += 1
        attempt_run_id = f"{run_id_prefix}-baseline-a{attempt_idx + 1}"
        env = os.environ.copy()
        env["ABLATION_RUN_ID"] = attempt_run_id
        if storage_state_path:
            env["PLAYWRIGHT_STORAGE_STATE"] = str(Path(storage_state_path).resolve())

        setup_exit_code: int | None = None
        try:
            if setup_cmd:
                s_proc = run_lifecycle_hook(setup_cmd, env=env, cwd=repo_root)
                setup_exit_code = s_proc.returncode
                if setup_exit_code != 0:
                    triage = classify_failure(s_proc.stderr, s_proc.stdout, setup_exit_code=setup_exit_code)
                    return {
                        "passed": False,
                        "flaky": False,
                        "attempts": attempts,
                        "first_failure_category": triage["category"],
                        "failure_triage": triage,
                        "quarantined_specs": [],
                        "run_id": attempt_run_id,
                    }

            run_out = run_fn(spec_path, env)
            passed = bool(run_out.get("passed"))
            last_res = dict(run_out)
            if passed:
                flaky = attempts > 1
                if flaky:
                    q_entry = (
                        record_quarantine_entry(
                            quarantine_file,
                            spec_path=str(spec_path),
                            failure_category=first_failure_category or "unknown",
                            flaky=True,
                        )
                        if quarantine_file
                        else {
                            "spec": str(spec_path).replace("\\", "/"),
                            "failure_category": first_failure_category or "unknown",
                            "flaky_count": 1,
                            "total_runs": attempts,
                        }
                    )
                    quarantined_specs.append(q_entry)
                return {
                    "passed": True,
                    "flaky": flaky,
                    "attempts": attempts,
                    "first_failure_category": first_failure_category,
                    "quarantined_specs": quarantined_specs,
                    "run_id": attempt_run_id,
                    **last_res,
                }

            triage = classify_failure(
                str(run_out.get("stderr") or ""),
                str(run_out.get("stdout") or ""),
                network_fatal_errors=run_out.get("network_fatal_errors"),
                auth_state=auth_state,
                setup_exit_code=setup_exit_code,
            )
            if first_failure_category is None:
                first_failure_category = triage["category"]
            last_res["failure_triage"] = triage
            if triage["category"] in ("auth_expired", "infra_timeout"):
                break
        finally:
            if teardown_cmd:
                try:
                    run_lifecycle_hook(teardown_cmd, env=env, cwd=repo_root)
                except Exception as td_err:
                    _logger.warning("baseline_retry_teardown_failed", extra={"error": str(td_err)})

    return {
        "passed": False,
        "flaky": False,
        "attempts": attempts,
        "first_failure_category": first_failure_category,
        "quarantined_specs": quarantined_specs,
        **last_res,
    }


def run_action_ablation(
    spec_path: Path,
    pom_path: Path | None = None,
    normal_passed: bool = True,
    env_extra: dict[str, str] | None = None,
    timeout_seconds: int = 45,
    *,
    run_selective_business: bool = True,
    ir_path: Path | None = None,
    storage_state_path: Path | str | None = None,
    run_id_prefix: str | None = None,
    setup_cmd: str | None = None,
    teardown_cmd: str | None = None,
    setup_boundary_steps: int | None = None,
    ablation_mode: str = "coarse",
    max_mutations: int | None = None,
    ablation_workers: int = 1,
    serialize_hooks: bool = False,
    budget_tracker: Any = None,
    baseline_step_ms: float | None = None,
    baseline_total_ms: float | None = None,
    extra_http_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Run Playwright on ablated temporary copies of `spec_path` (and `pom_path`)
    and produce an inspectable action-level ablation report.
    Uses IR-level ablation (`ablation_engine="ir"`) whenever `test_plan_ir.json`
    is available, falling back to regex ablation (`"regex_fallback"`) otherwise.
    """
    spec_path = Path(spec_path).resolve()

    # Optional standalone playwright-ablation-gate engine (ts-morph AST + AsyncLocalStorage per-action runtime gate)
    if ablation_mode == "standalone" or (os.getenv("QA_ABLATION_ENGINE") or "").strip().lower() == "standalone":
        from validators.standalone_ablation_gate import run_standalone_ablation_gate
        return run_standalone_ablation_gate(
            spec_path,
            per_action=True,
            max_mutations=max_mutations or 8,
            reset_state_cmd=(env_extra or {}).get("QA_RESET_STATE_CMD") or os.getenv("QA_RESET_STATE_CMD") or setup_cmd,
            timeout_seconds=max(timeout_seconds, 240),
            env_extra=env_extra,
            storage_state_path=storage_state_path,
            extra_http_headers=extra_http_headers,
        )

    spec_code = spec_path.read_text(encoding="utf-8")
    expect_lines = extract_expect_lines(spec_code)
    pom_code = ""
    if pom_path and Path(pom_path).exists():
        pom_path = Path(pom_path).resolve()
        pom_code = pom_path.read_text(encoding="utf-8")
    observed_actions = extract_observed_actions(pom_code, spec_code)

    # Resolve TestPlanIR artifact if provided or present alongside output/ir/<slug>.test_plan_ir.json
    resolved_ir_path = Path(ir_path).resolve() if ir_path and Path(ir_path).exists() else None
    if resolved_ir_path is None and spec_path.parent.name == "tests":
        cand_ir = spec_path.parent.parent / "ir" / f"{spec_path.name.removesuffix('.spec.ts')}.test_plan_ir.json"
        if cand_ir.exists():
            resolved_ir_path = cand_ir.resolve()

    loaded_plan = None
    ablation_engine = "regex_fallback"
    if resolved_ir_path is not None:
        try:
            from schemas.test_plan_ir import TestPlanIR

            loaded_plan = TestPlanIR.model_validate_json(resolved_ir_path.read_text(encoding="utf-8"))
            ablation_engine = "ir"
        except Exception:
            loaded_plan = None
            ablation_engine = "regex_fallback"

    effective_ss = str(Path(storage_state_path).resolve()) if storage_state_path else (
        getattr(loaded_plan, "storage_state_path", None) if loaded_plan is not None else None
    )
    effective_setup_steps = (
        setup_boundary_steps
        if setup_boundary_steps is not None
        else (int(getattr(loaded_plan, "setup_boundary_steps", 0) or 0) if loaded_plan is not None else 0)
    )
    if effective_ss:
        auth_boundary_mode = "storage_state"
    elif effective_setup_steps > 0:
        auth_boundary_mode = "explicit_steps"
    else:
        auth_boundary_mode = "legacy_regex"

    effective_prefix = run_id_prefix or f"ablation-{int(time.time() * 1000)}-{uuid.uuid4().hex[:4]}"
    baseline_run_id = f"{effective_prefix}-baseline"

    if not normal_passed:
        return {
            "verdict": "SKIPPED",
            "ablation_mode": "full_workflow",
            "ablation_engine": ablation_engine,
            "normal_run": "FAIL",
            "ablated_run": "SKIPPED",
            "observed_actions": observed_actions,
            "selected_for_ablation": [],
            "neutralized_actions": [],
            "ablated_lines": [],
            "expect_lines": expect_lines,
            "failed_assertion_or_condition": "",
            "workflow_related_failure": False,
            "infra_error_excluded": False,
            "modes": {},
            "returncode": None,
            "output": "Normal run did not pass; ablation skipped.",
            "storage_state_used": bool(effective_ss),
            "run_id": baseline_run_id,
            "setup_ran": False,
            "teardown_ran": False,
            "teardown_exit_code": None,
            "auth_boundary_mode": auth_boundary_mode,
        }

    if loaded_plan is not None:
        try:
            full_plan, full_lines = ablate_test_plan_ir(loaded_plan, mode="full_workflow")
            full_pom = _emit_ablated_pom_from_ir(full_plan) if full_lines else pom_code
            full_spec = spec_code
        except Exception as emit_err:
            return {
                "verdict": "ERROR",
                "ablation_mode": "full_workflow",
                "ablation_engine": "ir",
                "normal_run": "PASS",
                "ablated_run": "ERROR (IR_EMIT_FAILURE)",
                "observed_actions": observed_actions,
                "selected_for_ablation": [],
                "neutralized_actions": [],
                "ablated_lines": [],
                "expect_lines": expect_lines,
                "failed_assertion_or_condition": str(emit_err)[:240],
                "workflow_related_failure": False,
                "infra_error_excluded": True,
                "modes": {},
                "returncode": 1,
                "output": f"IR ablation emission failed: {emit_err}",
                "storage_state_used": bool(effective_ss),
                "run_id": baseline_run_id,
                "setup_ran": False,
                "teardown_ran": False,
                "teardown_exit_code": None,
                "auth_boundary_mode": auth_boundary_mode,
            }
    else:
        full_pom, full_spec, full_lines = ablate_workflow_actions(
            pom_code,
            spec_code,
            mode="full_workflow",
            auth_boundary_mode=auth_boundary_mode,
            setup_boundary_steps=effective_setup_steps,
        )

    if not full_lines:
        return {
            "verdict": "SURVIVED",
            "ablation_mode": "full_workflow",
            "ablation_engine": ablation_engine,
            "normal_run": "PASS",
            "ablated_run": "PASS (NO_ACTIONS_TO_ABLATE)",
            "observed_actions": observed_actions,
            "selected_for_ablation": [],
            "neutralized_actions": [],
            "ablated_lines": [],
            "expect_lines": expect_lines,
            "failed_assertion_or_condition": "",
            "workflow_related_failure": False,
            "infra_error_excluded": False,
            "modes": {},
            "returncode": 0,
            "output": "No state-mutating action lines found to ablate.",
            "storage_state_used": bool(effective_ss),
            "run_id": baseline_run_id,
            "setup_ran": False,
            "teardown_ran": False,
            "teardown_exit_code": None,
            "auth_boundary_mode": auth_boundary_mode,
        }

    hook_lock = threading.Lock() if serialize_hooks else None
    workers = max(1, int(ablation_workers))
    if (setup_cmd or teardown_cmd) and workers > 1 and not serialize_hooks:
        _logger.warning(
            "ablation_parallel_hooks_unserialized: workers=%d with setup_cmd/teardown_cmd without --serialize-hooks may contend on shared external state.",
            workers,
        )

    single_action_results: list[dict[str, Any]] = []
    survived_mutations: list[dict[str, Any]] = []
    mutation_score: float | None = None
    killed_direct_count = 0
    killed_coupled_count = 0
    survived_count = 0
    infra_error_count = 0
    app_regression_count = 0
    cap_reached_flag = False
    budget_exceeded_flag = False

    if ablation_mode in ("single_action", "all"):
        mutants = generate_single_action_mutants(
            pom_code,
            spec_code,
            loaded_plan=loaded_plan,
            auth_boundary_mode=auth_boundary_mode,
            setup_boundary_steps=effective_setup_steps,
            max_mutations=None,
        )
        total_candidates = len(mutants)
        cap_reached_by_max = max_mutations is not None and total_candidates > max_mutations
        if max_mutations is not None:
            mutants = mutants[:max_mutations]

        def _run_one_mutant(idx_and_mutant: tuple[int, dict[str, Any]]) -> dict[str, Any]:
            idx, m = idx_and_mutant
            worker_id = (idx % workers) + 1
            m_run_id = f"{effective_prefix}-w{worker_id}-m{idx + 1}"
            res = _execute_single_ablation(
                spec_path,
                pom_path,
                m["ablated_pom"],
                m["ablated_spec"],
                [m["ablated_line"]],
                expect_lines,
                "single_action",
                env_extra,
                timeout_seconds,
                storage_state_path=effective_ss,
                run_id=m_run_id,
                setup_cmd=setup_cmd,
                teardown_cmd=teardown_cmd,
                hook_lock=hook_lock,
                baseline_step_ms=baseline_step_ms,
                baseline_total_ms=baseline_total_ms,
                extra_http_headers=extra_http_headers,
                normal_passed=normal_passed,
            )
            if budget_tracker is not None:
                budget_tracker.record_mutation(1)
            raw_v = str(res.get("verdict") or "ERROR").upper()
            cls = str(
                res.get("classification")
                or (
                    "app_regression"
                    if raw_v == "APP_REGRESSION"
                    else ("killed" if raw_v == "KILLED" else ("survived" if raw_v == "SURVIVED" else "errored"))
                )
            )
            detailed = str(
                res.get("detailed_verdict")
                or (
                    "APP_REGRESSION"
                    if cls == "app_regression"
                    else ("KILLED_DIRECT" if cls == "killed" else ("SURVIVED" if cls == "survived" else "INFRA_ERROR"))
                )
            )
            entry: dict[str, Any] = {
                "mutation_id": m["mutation_id"],
                "step_index": m["step_index"],
                "action_kind": m["action_kind"],
                "target_property": m["target_property"],
                "action_role": m["action_role"],
                "line_number": m["line_number"],
                "classification": cls,
                "detailed_verdict": detailed,
                "verdict": raw_v,
                "run_id": m_run_id,
                "stage_root": res.get("stage_root"),
                "setup_ran": bool(res.get("setup_ran", False)),
                "teardown_ran": bool(res.get("teardown_ran", False)),
                "teardown_exit_code": res.get("teardown_exit_code"),
                "returncode": res.get("returncode"),
                "error": res.get("failed_assertion_or_condition") if (cls == "errored" or cls == "app_regression") else "",
                "output": res.get("output", ""),
            }
            if res.get("network_events"):
                entry["network_events"] = res["network_events"]
            if res.get("ablated_observation") is not None:
                entry["ablated_observation"] = res["ablated_observation"]
            return entry

        def _should_stop() -> bool:
            if budget_tracker is None:
                return False
            if hasattr(budget_tracker, "should_stop_mutations"):
                return bool(budget_tracker.should_stop_mutations())
            return budget_tracker.check_exceeded() is not None

        scheduled: list[tuple[int, dict[str, Any]]] = []
        for idx, m in enumerate(mutants):
            if _should_stop():
                break
            scheduled.append((idx, m))

        if workers == 1:
            for item in scheduled:
                if _should_stop():
                    break
                single_action_results.append(_run_one_mutant(item))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = []
                for item in scheduled:
                    if _should_stop():
                        break
                    futures.append(pool.submit(_run_one_mutant, item))
                for fut in as_completed(futures):
                    single_action_results.append(fut.result())

        single_action_results.sort(key=lambda r: (int(r.get("step_index", 0)), str(r.get("mutation_id", ""))))
        survived_mutations = [r for r in single_action_results if r["classification"] == "survived"]
        killed_direct_count = sum(1 for r in single_action_results if r.get("detailed_verdict") == "KILLED_DIRECT")
        killed_coupled_count = sum(1 for r in single_action_results if r.get("detailed_verdict") == "KILLED_COUPLED")
        killed_count = killed_direct_count + killed_coupled_count
        survived_count = len(survived_mutations)
        app_regression_count = sum(
            1
            for r in single_action_results
            if r.get("classification") == "app_regression" or r.get("detailed_verdict") == "APP_REGRESSION"
        )
        infra_error_count = sum(
            1
            for r in single_action_results
            if r.get("classification") == "errored" and r.get("detailed_verdict") != "APP_REGRESSION"
        )
        denom = killed_count + survived_count
        mutation_score = (killed_count / denom) if denom > 0 else None

        budget_status_obj = budget_tracker.to_status() if budget_tracker is not None else None
        cap_reached_flag = bool(
            cap_reached_by_max
            or (budget_status_obj is not None and (budget_status_obj.get("CAP_REACHED") or budget_status_obj.get("cap_reached")))
        )
        budget_exceeded_flag = bool(
            budget_status_obj is not None and (budget_status_obj.get("BUDGET_EXCEEDED") or budget_status_obj.get("exceeded"))
        )

        if ablation_mode == "single_action":
            if app_regression_count > 0:
                overall_v = "APP_REGRESSION"
            elif survived_count > 0:
                overall_v = "SURVIVED"
            elif infra_error_count > 0:
                overall_v = "INFRA_ERROR"
            elif killed_count > 0:
                overall_v = "KILLED"
            else:
                overall_v = "ERROR"
            abl_run_label = (
                "FAIL (APP_REGRESSION)"
                if overall_v == "APP_REGRESSION"
                else (
                    "ERROR (INFRA_ERROR)"
                    if overall_v == "INFRA_ERROR"
                    else ("PASS" if overall_v == "SURVIVED" else ("FAIL" if overall_v == "KILLED" else "ERROR"))
                )
            )
            sa_payload: dict[str, Any] = {
                "verdict": overall_v,
                "ablation_mode": "single_action",
                "ablation_engine": ablation_engine,
                "normal_run": "PASS",
                "ablated_run": abl_run_label,
                "observed_actions": observed_actions,
                "selected_for_ablation": [r["target_property"] for r in single_action_results],
                "neutralized_actions": [r["target_property"] for r in single_action_results],
                "ablated_lines": [r["target_property"] for r in single_action_results],
                "expect_lines": expect_lines,
                "failed_assertion_or_condition": "",
                "workflow_related_failure": overall_v == "KILLED",
                "infra_error_excluded": infra_error_count > 0,
                "modes": {"single_action": single_action_results},
                "single_action_results": single_action_results,
                "survived_mutations": survived_mutations,
                "mutation_score": mutation_score,
                "pre_hardening_score": mutation_score,
                "post_hardening_score": mutation_score,
                "killed_direct_count": killed_direct_count,
                "killed_coupled_count": killed_coupled_count,
                "survived_count": survived_count,
                "infra_error_count": infra_error_count,
                "app_regression_count": app_regression_count,
                "CAP_REACHED": cap_reached_flag,
                "BUDGET_EXCEEDED": budget_exceeded_flag,
                "returncode": 0 if overall_v == "KILLED" else 1,
                "output": "",
                "storage_state_used": bool(effective_ss),
                "run_id": baseline_run_id,
                "run_ids_by_mode": {"single_action": [r["run_id"] for r in single_action_results]},
                "setup_ran": any(r["setup_ran"] for r in single_action_results),
                "teardown_ran": all(r["teardown_ran"] for r in single_action_results) if (teardown_cmd and single_action_results) else False,
                "teardown_exit_code": single_action_results[-1]["teardown_exit_code"] if single_action_results else None,
                "auth_boundary_mode": auth_boundary_mode,
                "spec_path": str(spec_path),
            }
            if budget_status_obj is not None:
                budget_status_obj["CAP_REACHED"] = cap_reached_flag
                budget_status_obj["cap_reached"] = cap_reached_flag
                sa_payload["budget_status"] = budget_status_obj
            return sa_payload

    full_run_id = f"{effective_prefix}-ablation-full_workflow"
    full_res = _execute_single_ablation(
        spec_path,
        pom_path,
        full_pom,
        full_spec,
        full_lines,
        expect_lines,
        "full_workflow",
        env_extra,
        timeout_seconds,
        storage_state_path=effective_ss,
        run_id=full_run_id,
        setup_cmd=setup_cmd,
        teardown_cmd=teardown_cmd,
        hook_lock=hook_lock,
        baseline_step_ms=baseline_step_ms,
        baseline_total_ms=baseline_total_ms,
        extra_http_headers=extra_http_headers,
    )
    modes: dict[str, Any] = {"full_workflow": full_res}
    primary_res = full_res

    if run_selective_business and full_res["verdict"] == "KILLED":
        if loaded_plan is not None:
            biz_plan, biz_lines = ablate_test_plan_ir(loaded_plan, mode="business_action")
            biz_pom = _emit_ablated_pom_from_ir(biz_plan) if (biz_lines and len(biz_lines) < len(full_lines)) else ""
            biz_spec = spec_code
        else:
            biz_pom, biz_spec, biz_lines = ablate_workflow_actions(
                pom_code,
                spec_code,
                mode="business_action",
                auth_boundary_mode=auth_boundary_mode,
                setup_boundary_steps=effective_setup_steps,
            )

        if biz_lines and len(biz_lines) < len(full_lines):
            biz_run_id = f"{effective_prefix}-ablation-business_action"
            biz_res = _execute_single_ablation(
                spec_path,
                pom_path,
                biz_pom,
                biz_spec,
                biz_lines,
                expect_lines,
                "business_action",
                env_extra,
                timeout_seconds,
                storage_state_path=effective_ss,
                run_id=biz_run_id,
                setup_cmd=setup_cmd,
                teardown_cmd=teardown_cmd,
                hook_lock=hook_lock,
                baseline_step_ms=baseline_step_ms,
                baseline_total_ms=baseline_total_ms,
                extra_http_headers=extra_http_headers,
            )
            if biz_res.get("coupled_action_timeout"):
                dest_path = extract_destination_url_path(spec_code)
                if dest_path:
                    if loaded_plan is not None:
                        routed_plan, routed_lines = ablate_test_plan_ir(loaded_plan, mode="business_action", dest_path=dest_path)
                        routed_pom = _emit_ablated_pom_from_ir(routed_plan)
                        routed_spec = spec_code
                    else:
                        routed_pom, routed_spec, routed_lines = build_destination_routed_business_mutant(pom_code, spec_code, dest_path)
                    if routed_pom != biz_pom:
                        biz_res = _execute_single_ablation(
                            spec_path,
                            pom_path,
                            routed_pom,
                            routed_spec,
                            routed_lines,
                            expect_lines,
                            "business_action",
                            env_extra,
                            timeout_seconds,
                            storage_state_path=effective_ss,
                            run_id=f"{biz_run_id}-routed",
                            setup_cmd=setup_cmd,
                            teardown_cmd=teardown_cmd,
                            hook_lock=hook_lock,
                            baseline_step_ms=baseline_step_ms,
                            baseline_total_ms=baseline_total_ms,
                            extra_http_headers=extra_http_headers,
                        )
            modes["business_action"] = biz_res
            if biz_res["verdict"] in ("SURVIVED", "ERROR", "APP_REGRESSION"):
                primary_res = biz_res

    coarse_app_reg = 1 if primary_res.get("verdict") == "APP_REGRESSION" else 0
    result_payload = {
        "verdict": primary_res["verdict"],
        "ablation_mode": primary_res["ablation_mode"],
        "ablation_engine": ablation_engine,
        "normal_run": primary_res["normal_run"],
        "ablated_run": primary_res["ablated_run"],
        "observed_actions": observed_actions,
        "selected_for_ablation": primary_res["ablated_lines"],
        "neutralized_actions": primary_res["ablated_lines"],
        "ablated_lines": primary_res["ablated_lines"],
        "expect_lines": expect_lines,
        "failed_assertion_or_condition": primary_res["failed_assertion_or_condition"],
        "workflow_related_failure": primary_res["workflow_related_failure"],
        "infra_error_excluded": primary_res["infra_error_excluded"],
        "modes": modes,
        "returncode": primary_res["returncode"],
        "output": primary_res["output"],
        "storage_state_used": bool(effective_ss),
        "run_id": primary_res.get("run_id") or baseline_run_id,
        "run_ids_by_mode": {k: v.get("run_id") for k, v in modes.items() if isinstance(v, dict)},
        "setup_ran": bool(primary_res.get("setup_ran", False)),
        "teardown_ran": bool(primary_res.get("teardown_ran", False)),
        "teardown_exit_code": primary_res.get("teardown_exit_code"),
        "auth_boundary_mode": auth_boundary_mode,
        "spec_path": str(spec_path),
        "app_regression_count": coarse_app_reg,
        "CAP_REACHED": False,
        "BUDGET_EXCEEDED": False,
    }
    if ablation_mode == "all":
        result_payload["single_action_results"] = single_action_results
        result_payload["survived_mutations"] = survived_mutations
        result_payload["mutation_score"] = mutation_score
        result_payload["pre_hardening_score"] = mutation_score
        result_payload["post_hardening_score"] = mutation_score
        result_payload["killed_direct_count"] = killed_direct_count
        result_payload["killed_coupled_count"] = killed_coupled_count
        result_payload["survived_count"] = survived_count
        result_payload["infra_error_count"] = infra_error_count
        result_payload["app_regression_count"] = max(coarse_app_reg, app_regression_count)
        result_payload["CAP_REACHED"] = cap_reached_flag
        result_payload["BUDGET_EXCEEDED"] = budget_exceeded_flag
    if budget_tracker is not None:
        b_status = budget_tracker.to_status()
        result_payload["budget_status"] = b_status
        result_payload["CAP_REACHED"] = bool(result_payload.get("CAP_REACHED") or b_status.get("CAP_REACHED"))
        result_payload["BUDGET_EXCEEDED"] = bool(result_payload.get("BUDGET_EXCEEDED") or b_status.get("BUDGET_EXCEEDED"))
    if primary_res.get("verdict") == "SURVIVED" and primary_res.get("ablated_observation"):
        result_payload["ablated_observation"] = primary_res["ablated_observation"]
    return result_payload
