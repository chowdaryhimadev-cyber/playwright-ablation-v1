"""Closed-Loop Self-Correction Brain for v5 Playwright Generation.

Orchestrates:
  1. Live Playwright verification
  2. Deterministic Honesty Classifier (APP_BUG vs TEST_BUG — never hides real app bugs)
  3. Bounded reasoning-tier LLM repair for TEST_BUG and SURVIVED ablation mutants
  4. Strict mechanical anti-cheat guardrails (single AST gate, no action deletion, no secret leaks)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

from agents.explorer_v2.tao_runner import _goal_expects_error_state
from agents.explorer_v2.xray_observer import extract_script_url_from_stack, is_same_registrable_origin
from utils.v4_idiomatic_emitter import validate_spec_with_single_ast_gate
from validators.standalone_ablation_gate import run_standalone_ablation_gate

REPO_ROOT = Path(__file__).resolve().parents[1]

_ACTION_CALL_RE = re.compile(
    r"\.\s*(?:click|dblclick|fill|selectOption|check|uncheck|press|pressSequentially|reload)\s*\("
)
_EXPECT_CALL_RE = re.compile(r"\bexpect\s*\(")
_APP_BUG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bHTTP\s*5\d{2}\b|\bstatus\s*(?:code)?\s*[:=]?\s*5\d{2}\b|\b500\s+Internal Server Error\b|\b502\s+Bad Gateway\b|\b503\s+Service Unavailable\b|\b504\s+Gateway Timeout\b", re.IGNORECASE),
    re.compile(r"\b(?:Uncaught\s+(?:TypeError|ReferenceError|SyntaxError|RangeError)|Application error:\s*a client-side exception|Unhandled Runtime Error)\b", re.IGNORECASE),
    re.compile(r"\bERR_CONNECTION_REFUSED\b|\bERR_NAME_NOT_RESOLVED\b", re.IGNORECASE),
)
_ERROR_ENSHRINEMENT_RE = re.compile(
    r"\b(?:"
    r"save\s+failed"
    r"|failed"
    r"|error"
    r"|500|502|503|504"
    r"|internal\s+server\s+error"
    r"|something\s+went\s+wrong"
    r"|unavailable"
    r"|exception"
    r"|bad\s+gateway"
    r"|service\s+unavailable"
    r")\b",
    re.IGNORECASE,
)
_QUOTED_OR_REGEX_LIT_RE = re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)"|\'([^\'\\]*(?:\\.[^\'\\]*)*)\'|/([^/\n\\]+(?:\\.[^/\n\\]*)*)/[gimsuy]*')


def _extract_gate_baseline_timeout_error(ab_res: dict[str, Any] | None) -> str | None:
    """Return the Playwright TimeoutError message if the Ablation Gate returned BASELINE_FAILED due to a timeout."""
    if not isinstance(ab_res, dict):
        return None
    raw_gate = ab_res.get("raw_gate_report") or {}
    files = raw_gate.get("files") if isinstance(raw_gate, dict) else None
    if not isinstance(files, list):
        return None
    for f_entry in files:
        if not isinstance(f_entry, dict):
            continue
        ab_obj = f_entry.get("ablation") or {}
        if str(ab_obj.get("verdict") or "").upper() != "BASELINE_FAILED":
            continue
        test_errs = [str(t.get("error") or "") for t in (ab_obj.get("tests") or []) if isinstance(t, dict)]
        combined = "\n".join(test_errs) or str(ab_obj.get("output") or "")
        if "TimeoutError" in combined or "Timeout " in combined or "timed out" in combined.lower():
            return combined[:2400]
    return None


def _extract_app_bug_signals_from_trace_zip(trace_zip_path: Path, *, target_url: str = "") -> list[dict[str, Any]]:
    """Inspect a Playwright `trace.zip` to extract live HTTP >= 500 responses and uncaught `pageerror` events."""
    signals: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    if not trace_zip_path.is_file():
        return signals
    try:
        with zipfile.ZipFile(trace_zip_path, "r") as zf:
            for member in zf.namelist():
                if member.endswith(".network"):
                    for line in zf.read(member).decode("utf-8", errors="replace").splitlines():
                        if not line.strip():
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        if ev.get("type") != "resource-snapshot":
                            continue
                        snap = ev.get("snapshot") or {}
                        req = snap.get("request") or {}
                        resp = snap.get("response") or {}
                        status = int(resp.get("status") or 0)
                        if status >= 500:
                            method = str(req.get("method") or "GET").upper()
                            url = str(req.get("url") or "")
                            is_fp = is_same_registrable_origin(url, target_url) if (url and target_url) else True
                            key = ("http_5xx", str(status), f"{method} {url}")
                            if key not in seen and is_fp:
                                seen.add(key)
                                signals.append(
                                    {"kind": "http_5xx", "status": status, "method": method, "url": url, "is_first_party": is_fp, "phase": "REPLAY"}
                                )
                elif member.endswith(".trace"):
                    for line in zf.read(member).decode("utf-8", errors="replace").splitlines():
                        if not line.strip():
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        ev_type = str(ev.get("type") or "")
                        if ev_type == "error":
                            msg = str(ev.get("message") or "").strip()
                            stack = str(ev.get("stack") or "")
                            if msg:
                                script_url = extract_script_url_from_stack(stack)
                                is_fp = is_same_registrable_origin(script_url, target_url) if (script_url and target_url) else False
                                key = ("pageerror", msg[:120], "")
                                if key not in seen and is_fp:
                                    seen.add(key)
                                    signals.append({"kind": "pageerror", "message": msg[:300], "stack": stack[:1200], "script_url": script_url, "is_first_party": is_fp, "phase": "REPLAY"})
                        elif ev_type == "event" and ev.get("method") == "pageError":
                            err_obj = (ev.get("params") or {}).get("error") or {}
                            msg = str(err_obj.get("message") or err_obj or "").strip()
                            stack = str(err_obj.get("stack") or "")
                            if msg:
                                script_url = extract_script_url_from_stack(stack)
                                is_fp = is_same_registrable_origin(script_url, target_url) if (script_url and target_url) else False
                                key = ("pageerror", msg[:120], "")
                                if key not in seen and is_fp:
                                    seen.add(key)
                                    signals.append({"kind": "pageerror", "message": msg[:300], "stack": stack[:1200], "script_url": script_url, "is_first_party": is_fp, "phase": "REPLAY"})
    except Exception:
        pass
    return signals


def _collect_playwright_trace_app_bugs(out_dir: Path, since_epoch: float, *, target_url: str = "") -> list[dict[str, Any]]:
    """Find `trace.zip` artifacts written during the just-completed Playwright run and extract 5xx/pageerror signals."""
    tr_root = out_dir / "test-results"
    if not tr_root.is_dir():
        return []
    zips = [
        p
        for p in tr_root.rglob("trace.zip")
        if p.is_file() and p.stat().st_mtime >= (since_epoch - 2.0)
    ]
    zips.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    signals: list[dict[str, Any]] = []
    for zp in zips[:3]:
        signals.extend(_extract_app_bug_signals_from_trace_zip(zp, target_url=target_url))
    return signals


def classify_playwright_failure(
    pw_stdout: str,
    pw_stderr: str,
    trace_payload: dict[str, Any] | None = None,
    *,
    goal: str = "",
    pw_app_bug_signals: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Deterministically classify a Playwright run/failure as `APP_BUG` or `TEST_BUG`.

    Returns `(classification, reason)`. Never masks genuine 5xx/pageerror/server crashes as test bugs
    unless the user goal explicitly asks to verify an error/5xx state.
    """
    eff_goal = goal or str(((trace_payload or {}).get("planned_contract") or {}).get("raw_goal") or "")
    if _goal_expects_error_state(eff_goal):
        return "TEST_BUG", "Goal explicitly targets an error/failure state; treating Playwright mismatch as TEST_BUG."

    for sig in pw_app_bug_signals or []:
        if sig.get("kind") == "http_5xx":
            return (
                "APP_BUG",
                f"HTTP {sig.get('status')} on {sig.get('method', 'REQUEST')} {sig.get('url') or sig.get('path', '')}".strip(),
            )
        if sig.get("kind") == "pageerror":
            return "APP_BUG", f"Uncaught pageerror during Playwright replay: {str(sig.get('message') or '')[:180]}"

    combined = f"{pw_stdout or ''}\n{pw_stderr or ''}"
    for pat in _APP_BUG_PATTERNS:
        m = pat.search(combined)
        if m:
            return "APP_BUG", f"Detected runtime application/server error in Playwright output: {m.group(0)!r}"

    if trace_payload:
        for sig in trace_payload.get("app_bug_signals") or []:
            if sig.get("kind") == "http_5xx":
                return (
                    "APP_BUG",
                    f"HTTP {sig.get('status')} on {sig.get('method', 'REQUEST')} {sig.get('url') or sig.get('path', '')}".strip(),
                )
            if sig.get("kind") == "pageerror":
                return "APP_BUG", f"Uncaught pageerror during exploration: {str(sig.get('message') or '')[:180]}"
        for tr in trace_payload.get("turn_records") or []:
            tel = tr.get("telemetry_summary") or {}
            for resp in tel.get("responses") or []:
                m_st = re.search(r"->\s*(5\d{2})\b", str(resp))
                if m_st:
                    return "APP_BUG", f"Server returned HTTP {m_st.group(1)} during workflow ({resp})."
            for perr in tel.get("console_errors") or []:
                if any(tok in str(perr) for tok in ("500", "502", "503", "504", "Uncaught")):
                    return "APP_BUG", f"Application runtime error observed: {str(perr)[:180]}"

    return "TEST_BUG", "Failure appears to be a locator, timing, or assertion issue in the generated test."


classify_failure = classify_playwright_failure


def count_spec_actions(code: str) -> int:
    return len(_ACTION_CALL_RE.findall(code or ""))


def count_spec_expects(code: str) -> int:
    return len(_EXPECT_CALL_RE.findall(code or ""))


def extract_spec_action_lines(code: str) -> list[str]:
    """Extract executable user action statements in order for mechanical action-preservation checks."""
    out: list[str] = []
    for line in (code or "").splitlines():
        s = line.strip()
        if not s or s.startswith("//") or s.startswith("*"):
            continue
        if _ACTION_CALL_RE.search(s):
            out.append(s)
    return out


def _describe_dropped_actions(original_code: str, candidate_code: str) -> str:
    orig_lines = extract_spec_action_lines(original_code)
    cand_norm = {re.sub(r"\s+", " ", ln) for ln in extract_spec_action_lines(candidate_code)}
    missing = [ln for ln in orig_lines if re.sub(r"\s+", " ", ln) not in cand_norm]
    if missing:
        return "; ".join(missing[:3])
    return f"{len(orig_lines) - len(extract_spec_action_lines(candidate_code))} executable action(s)"


def validate_repaired_spec_guardrails(
    original_code: str,
    candidate_code: str,
    candidate_path: Path,
    *,
    trigger: str,
    env_values: dict[str, str] | None = None,
    goal: str = "",
) -> tuple[bool, list[str], dict[str, Any]]:
    """Mechanically enforce anti-cheat guardrails before accepting any LLM-repaired `.spec.ts`."""
    errors: list[str] = []
    if not candidate_code or "test(" not in candidate_code:
        return False, ["Repaired spec is empty or missing test(...) block."], {"passed": False}

    # 1. Secret leak guard
    for k, v in (env_values or {}).items():
        if v and len(v) >= 4 and any(tok in k.upper() for tok in ("PASS", "SECRET", "TOKEN", "KEY")):
            if v in candidate_code:
                errors.append(f"Plaintext secret from env var '{k}' leaked into repaired spec.")

    # 1b. Saved auth storageState preservation guard
    if "test.use({" in (original_code or "") and "storageState" in (original_code or ""):
        if "test.use({" not in candidate_code or "storageState" not in candidate_code:
            errors.append(
                "Anti-cheat guardrail rejected repair: `test.use({ storageState: ... })` was removed from authenticated spec."
            )

    # 2. Strict action-preservation guard on EVERY repair round (including ast_fail, playwright_fail, ablation_survived)
    orig_actions = count_spec_actions(original_code)
    cand_actions = count_spec_actions(candidate_code)
    if cand_actions < orig_actions:
        missing_desc = _describe_dropped_actions(original_code, candidate_code)
        errors.append(
            f"Anti-cheat guardrail rejected repair: action count dropped from {orig_actions} to {cand_actions} "
            f"during {trigger} repair. You dropped an executable action ({missing_desc}). "
            "Preserve every user action while fixing only the broken locator/assertion."
        )

    # 3. Assertion-preservation guard
    orig_expects = count_spec_expects(original_code)
    cand_expects = count_spec_expects(candidate_code)
    if trigger == "ablation_survived" and cand_expects < orig_expects:
        errors.append(
            f"Anti-cheat guardrail rejected repair: expect() count dropped from {orig_expects} to {cand_expects} during ablation tightening."
        )
    if cand_expects == 0:
        errors.append("Repaired spec has zero expect() assertions.")

    # 3b. Anti-tautology guard on ablation tightening: forbid newly added pre-submit self-echo expect(sameInput).toHaveValue(...)
    if trigger == "ablation_survived":
        orig_have_val_lines = {
            re.sub(r"\s+", " ", ln.strip())
            for ln in (original_code or "").splitlines()
            if ".toHaveValue(" in ln
        }
        cand_lines = (candidate_code or "").splitlines()
        for idx_ln, ln in enumerate(cand_lines):
            norm_ln = re.sub(r"\s+", " ", ln.strip())
            if ".toHaveValue(" not in norm_ln or norm_ln in orig_have_val_lines:
                continue
            m_exp = re.search(r"expect\s*\((.+?)\)\s*\.toHaveValue\s*\(", norm_ln)
            if not m_exp:
                continue
            target_loc = m_exp.group(1).strip()
            preceding = "\n".join(cand_lines[:idx_ln])
            following = "\n".join(cand_lines[idx_ln + 1 :])
            filled_before = f"{target_loc}.fill(" in preceding
            submitted_after = bool(re.search(r"\.\s*(?:click|press)\s*\(", following))
            if filled_before and submitted_after:
                errors.append(
                    "Anti-cheat guardrail rejected repair: pre-submit self-echo `expect(sameInput).toHaveValue(...)` "
                    "is forbidden for killing a surviving `.fill()` mutant. Verify a post-action outcome instead."
                )
                break

    # 3c. Anti-bug-enshrinement guard: on happy-path goals, forbid introducing new assertions matching error/failure banners
    if not _goal_expects_error_state(goal):
        orig_norm_lines = {re.sub(r"\s+", " ", ln.strip()) for ln in (original_code or "").splitlines()}
        orig_lower = (original_code or "").lower()
        goal_lower = (goal or "").lower()
        for ln in (candidate_code or "").splitlines():
            norm_ln = re.sub(r"\s+", " ", ln.strip())
            if not norm_ln or norm_ln.startswith("//") or norm_ln in orig_norm_lines:
                continue
            if not re.search(r"\b(?:expect\s*\(|toHaveText\s*\(|toContainText\s*\(|getByText\s*\()", norm_ln):
                continue
            for lit_m in _QUOTED_OR_REGEX_LIT_RE.finditer(norm_ln):
                lit_val = (lit_m.group(1) or lit_m.group(2) or lit_m.group(3) or "").strip()
                if not lit_val:
                    continue
                err_m = _ERROR_ENSHRINEMENT_RE.search(lit_val)
                if err_m:
                    phrase = err_m.group(0).strip()
                    if phrase.lower() not in orig_lower and phrase.lower() not in goal_lower:
                        errors.append(
                            "Anti-cheat guardrail rejected repair: attempted to enshrine an application error state "
                            f"({lit_val!r}) as an expected assertion on a happy-path goal."
                        )
                        break
            if any("attempted to enshrine an application error state" in e for e in errors):
                break

    # 4. Single AST Gate verification (waitForTimeout, networkidle, force:true, conditional expect, etc.)
    tmp_path = candidate_path.with_name(f".repair_cand_{candidate_path.name}")
    try:
        tmp_path.write_text(candidate_code, encoding="utf-8")
        ast_report = validate_spec_with_single_ast_gate(tmp_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass

    if not ast_report.get("passed"):
        viols = ast_report.get("violations") or []
        summary_v = "; ".join(f"[Rule {v.get('ruleId')}] {v.get('message')}" for v in viols[:4])
        errors.append(f"Single AST Gate rejected repaired spec: {summary_v or ast_report.get('stderr', '')[:240]}")

    return len(errors) == 0, errors, ast_report


def _extract_final_subgoal_aria_snapshot(trace_payload: dict[str, Any] | None) -> tuple[str, str]:
    """Return `(subgoal_id, aria_snapshot)` for the final SubGoal captured in `v4_trace.json`."""
    if not trace_payload:
        return "", ""
    aria_map = trace_payload.get("subgoal_aria_snapshots") or {}
    if not isinstance(aria_map, dict) or not aria_map:
        return "", ""

    def _sg_order_key(item: tuple[str, Any]) -> tuple[int, str]:
        m = re.search(r"(\d+)$", str(item[0]))
        return (int(m.group(1)) if m else 0, str(item[0]))

    ordered = sorted(aria_map.items(), key=_sg_order_key)
    sg_id, snap = ordered[-1]
    return str(sg_id), str(snap or "")[:3000]


def _summarize_trace_for_repair(trace_payload: dict[str, Any] | None) -> str:
    if not trace_payload:
        return "No trace available."
    lines: list[str] = [
        f"start_url: {trace_payload.get('start_url', '')}",
        f"raw_goal: {(trace_payload.get('planned_contract') or {}).get('raw_goal', '')}",
    ]
    turns = trace_payload.get("turn_records") or []
    # Keep the last observed turn of each subgoal + any turn with meaningful delta
    compact_turns: list[dict[str, Any]] = []
    for idx, tr in enumerate(turns):
        is_last_of_sg = idx == len(turns) - 1 or turns[idx + 1].get("subgoal_id") != tr.get("subgoal_id")
        if is_last_of_sg or (tr.get("diff_summary") or {}).get("has_meaningful_delta"):
            compact_turns.append(tr)
    resps = []
    for tr in compact_turns[-12:]:
        lines.append(
            f"- {tr.get('subgoal_id')} turn {tr.get('turn_index')} ({tr.get('outcome')}): "
            f"url_before={tr.get('url_before')} -> url_after={tr.get('url_after')} "
            f"action={tr.get('raw_action', {}).get('action')} loc={tr.get('resolved_locator')}"
        )
        vis = tr.get("visible_sample") or []
        if vis:
            lines.append("  visible: " + " | ".join(str(v) for v in vis[:12]))
        resps = (tr.get("telemetry_summary") or {}).get("responses") or []
        if resps:
            lines.append("  net: " + ", ".join(str(r) for r in resps[:6]))
    aria_map = trace_payload.get("subgoal_aria_snapshots") or {}
    if aria_map:
        lines.append("\nCAPTURED CHROMIUM ARIA SNAPSHOTS (EXACT ROLES & ACCESSIBLE NAMES):")
        for sg_id, aria_txt in list(aria_map.items())[:4]:
            lines.append(f"[{sg_id} aria_snapshot]:\n{str(aria_txt)[:1500]}")
    return "\n".join(lines)[:8000]


def _capture_live_aria_snapshot_sync(url: str, storage_state_path: Path | str | None = None) -> str:
    """Best-effort quick headless Chromium `aria_snapshot()` for live locator grounding during repair."""
    if not url or not url.startswith(("http://", "https://")):
        return ""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx_kwargs: dict[str, Any] = {"viewport": {"width": 1280, "height": 720}}
                if storage_state_path and Path(storage_state_path).is_file():
                    ctx_kwargs["storage_state"] = str(Path(storage_state_path).resolve())
                context = browser.new_context(**ctx_kwargs)
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=10000)
                return str(page.locator("body").aria_snapshot() or "")[:3500]
            finally:
                browser.close()
    except Exception:
        return ""


def _extract_repair_json(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) >= 2:
            body = parts[1].strip()
            if body.lower().startswith("json"):
                body = body[4:].strip()
            text = body
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return json.loads(text[start : end + 1])
    return json.loads(text)


def _request_spec_repair(
    *,
    trigger: str,
    current_spec: str,
    error_context: str,
    trace_summary: str,
    llm_callable: Callable[[str], str] | None = None,
) -> tuple[str, str]:
    """Ask reasoning-tier LLM for a surgical Playwright spec repair. Returns `(diagnosis, updated_spec)`."""
    if trigger == "ast_fail":
        task_instruction = (
            "The generated Playwright `.spec.ts` failed the static AST gate before execution.\n"
            "Your job: fix ONLY the reported AST violations (e.g. replace hardcoded credentials with `process.env.TEST_EMAIL || ''` / "
            "`process.env.TEST_PASSWORD || ''`, or disambiguate naked/raw locators with semantic Playwright locators) while keeping all user actions and assertions intact.\n"
        )
    elif trigger == "ablation_survived":
        task_instruction = (
            "One or more user actions SURVIVED per-action ablation (neutralizing the action still let the test pass green).\n"
            "Your job: strengthen the assertions in the `.spec.ts` so every surviving user action is genuinely verified "
            "against observable POST-ACTION page/DOM/URL/API state from the trace.\n"
            "- NEVER delete user actions to inflate the ablation score.\n"
            "- NEVER add a pre-submit self-echo `expect(sameInput).toHaveValue(...)` immediately after `.fill(...)` before form submission "
            "(that only tests Playwright's `.fill()`, not the application). Only assert post-action outcomes (echoed confirmation text, updated DOM state, API status/payload, or validation error).\n"
            "- NEVER hardcode plaintext secrets; if an env-backed field (e.g. process.env.TEST_PASSWORD) is echoed on the results page, "
            "assert with `process.env.TEST_PASSWORD || ''`.\n"
            "- If a field's value is displayed on the page after submission, add an awaited web-first `expect(...)` checking it.\n"
        )
    else:
        task_instruction = (
            "The generated Playwright `.spec.ts` failed during live execution.\n"
            "Your job: make the minimal surgical fix to locators, ordering, or assertions so the test passes reliably.\n"
            "- Keep all core user-goal actions intact.\n"
            "- Use semantic Playwright locators (`getByRole`, `getByLabel`, `getByPlaceholder`, `getByText`, `getByTestId`).\n"
            "- If a post-submit confirmation assertion (`toContainText` / `toHaveText` / `toBeVisible`) timed out, "
            "do NOT just rewrite the failing confirmation assertion again. Inspect the 2-3 preceding actions for an SPA "
            "tab/modal transition race (e.g., clicking a tab and immediately filling an input whose placeholder/label "
            "matches the previous tab before the new tab's form/submit button mounts) and insert a web-first "
            "`await expect(<new form submit button or label>).toBeVisible()` gate BEFORE `.fill(...)`.\n"
        )

    prompt = (
        "You are a senior Playwright test reliability engineer repairing an auto-generated `.spec.ts` file.\n\n"
        + task_instruction
        + "STRICT RULES (mechanically enforced — violations will be rejected):\n"
        "1. NEVER use `page.waitForTimeout(...)`, `networkidle`, `{ force: true }`, `any`, XPath, or conditional `if (...) { expect(...) }`.\n"
        "2. All Playwright actions and `expect(...)` assertions MUST be awaited web-first calls.\n"
        "3. Preserve all `// [PC-x]` comment tags so contract coverage remains 100%.\n"
        "4. Return ONLY a JSON object: {\"diagnosis\": \"1-2 sentence root cause\", \"updated_spec\": \"<full TypeScript file>\"}\n\n"
        f"FAILURE / ABLATION CONTEXT:\n{error_context[:3000]}\n\n"
        f"OBSERVED TRACE CONTEXT:\n{trace_summary}\n\n"
        f"CURRENT SPEC:\n```ts\n{current_spec}\n```\n"
    )
    if llm_callable is not None:
        raw = llm_callable(prompt)
    else:
        from utils.llm_client import call_llm

        raw = call_llm(prompt, tier="reasoning", max_tokens=4096)

    parsed = _extract_repair_json(raw)
    diagnosis = str(parsed.get("diagnosis") or "Applied surgical repair").strip()
    updated_spec = str(parsed.get("updated_spec") or "").strip()
    if updated_spec.startswith("```"):
        lines = updated_spec.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        updated_spec = "\n".join(lines).strip()
    if updated_spec and not updated_spec.endswith("\n"):
        updated_spec += "\n"
    return diagnosis, updated_spec


def _run_playwright_spec(
    spec_path: Path,
    *,
    out_dir: Path,
    origin_url: str,
    use_auth: bool,
    env_values: dict[str, str] | None,
    storage_state_path: Path | str | None = None,
) -> dict[str, Any]:
    pw_env = os.environ.copy()
    if env_values:
        pw_env.update(env_values)
    pw_env["PLAYWRIGHT_BASE_URL"] = origin_url
    pw_env["BASE_URL"] = origin_url
    pw_env["QA_WORKSPACE_OUTPUT"] = str(out_dir)
    if storage_state_path:
        ss_str = str(Path(storage_state_path).resolve())
        pw_env["PW_STORAGE_STATE"] = ss_str
        pw_env["QA_STORAGE_STATE"] = ss_str
        pw_env["PLAYWRIGHT_STORAGE_STATE"] = ss_str
        pw_env["NO_AUTH"] = "0"
        pw_env["USE_AUTH"] = "1"
    else:
        pw_env["NO_AUTH"] = "0" if use_auth else "1"
        pw_env["USE_AUTH"] = "1" if use_auth else "0"
    npx_bin = "npx.cmd" if os.name == "nt" else "npx"
    started_at = time.time()
    proc = subprocess.run(
        [npx_bin, "playwright", "test", spec_path.name, "--reporter=line", "--trace=on"],
        cwd=str(REPO_ROOT),
        env=pw_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    pw_app_bug_signals = _collect_playwright_trace_app_bugs(out_dir, started_at, target_url=origin_url)
    return {
        "passed": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": (proc.stdout or "")[-2500:],
        "stderr": (proc.stderr or "")[-1200:],
        "app_bug_signals": pw_app_bug_signals,
    }


def run_v4_verify_and_repair_loop(
    spec_path: Path,
    *,
    out_dir: Path,
    origin_url: str,
    use_auth: bool,
    verify_ablation: bool,
    max_mutations: int,
    reset_state_cmd: str | None,
    env_values: dict[str, str] | None,
    trace_payload: dict[str, Any] | None = None,
    initial_ast_report: dict[str, Any] | None = None,
    max_repair_rounds: int = 2,
    storage_state_path: Path | str | None = None,
    repair_llm_callable: Callable[[str], str] | None = None,
    playwright_runner: Callable[[Path], dict[str, Any]] | None = None,
    ablation_runner: Callable[[Path], dict[str, Any]] | None = None,
    audit_recorder: Any | None = None,
) -> dict[str, Any]:
    """Run AST Repair (if needed) + Live Playwright + Per-Action Ablation with bounded self-correction."""
    def _audit(stage: str, owner_code: str, status: str, detail: str = "") -> None:
        if audit_recorder is not None:
            try:
                audit_recorder.emit(stage, owner_code, status, detail=detail)
            except Exception:
                pass
    eff_env_for_gate = dict(env_values or {})
    if storage_state_path:
        eff_env_for_gate["PW_STORAGE_STATE"] = str(Path(storage_state_path).resolve())
    pw_run = playwright_runner or (
        lambda p: _run_playwright_spec(
            p,
            out_dir=out_dir,
            origin_url=origin_url,
            use_auth=use_auth,
            env_values=env_values,
            storage_state_path=storage_state_path,
        )
    )
    ab_run = ablation_runner or (
        lambda p: run_standalone_ablation_gate(
            p,
            per_action=True,
            max_mutations=max_mutations,
            reset_state_cmd=reset_state_cmd,
            env_extra=eff_env_for_gate,
            base_url=origin_url,
            use_auth=True if storage_state_path else use_auth,
            storage_state_path=storage_state_path,
        )
    )

    repair_history: list[dict[str, Any]] = []
    trace_summary = _summarize_trace_for_repair(trace_payload)
    raw_goal = str(((trace_payload or {}).get("planned_contract") or {}).get("raw_goal") or "")
    expects_error_state = _goal_expects_error_state(raw_goal)
    ast_rounds_used = 0
    runtime_rounds_used = 0
    final_ast_report = initial_ast_report

    # Phase 0: Separate pre-replay AST repair budget (up to 1 round; does NOT steal runtime Playwright/Ablation repair rounds)
    if initial_ast_report is not None and not initial_ast_report.get("passed"):
        if max_repair_rounds <= 0:
            return {
                "exit_code": 2,
                "verdict": "FAILED_AST",
                "final_ast": final_ast_report,
                "initial_playwright": None,
                "final_playwright": None,
                "initial_ablation": None,
                "final_ablation": None,
                "repair_rounds_used": 0,
                "repair_history": repair_history,
            }
        ast_rounds_used += 1
        orig_bytes = spec_path.read_bytes()
        orig_code = orig_bytes.decode("utf-8")
        err_ctx = "Initial AST Gate violations:\n" + json.dumps(
            initial_ast_report.get("violations") or [], indent=2, ensure_ascii=False
        )
        ok_guard = False
        guard_errs: list[str] = []
        ast_after: dict[str, Any] = initial_ast_report
        diagnosis = ""
        cand_code = ""
        for _guard_attempt in range(2):
            try:
                diagnosis, cand_code = _request_spec_repair(
                    trigger="ast_fail",
                    current_spec=orig_code,
                    error_context=err_ctx,
                    trace_summary=trace_summary,
                    llm_callable=repair_llm_callable,
                )
                ok_guard, guard_errs, ast_after = validate_repaired_spec_guardrails(
                    orig_code, cand_code, spec_path, trigger="ast_fail", env_values=env_values, goal=raw_goal
                )
            except Exception as llm_exc:
                diagnosis, ok_guard, guard_errs, ast_after = f"Repair LLM error: {llm_exc}", False, [str(llm_exc)], initial_ast_report
                cand_code = ""
                break
            if ok_guard:
                break
            # Immediate retry with explicit guardrail feedback if an action was dropped or AST violation remained
            err_ctx = err_ctx + "\n\nPREVIOUS PATCH REJECTED BY GUARDRAIL:\n" + "\n".join(guard_errs)

        if not ok_guard:
            repair_history.append(
                {
                    "round": ast_rounds_used,
                    "trigger": "ast_fail",
                    "classification": "TEST_BUG",
                    "diagnosis": diagnosis,
                    "accepted": False,
                    "guardrail_errors": guard_errs,
                }
            )
            return {
                "exit_code": 2,
                "verdict": "FAILED_AST",
                "final_ast": ast_after,
                "initial_playwright": None,
                "final_playwright": None,
                "initial_ablation": None,
                "final_ablation": None,
                "repair_rounds_used": ast_rounds_used,
                "repair_history": repair_history,
            }

        spec_path.write_text(cand_code, encoding="utf-8")
        final_ast_report = ast_after
        repair_history.append(
            {
                "round": ast_rounds_used,
                "trigger": "ast_fail",
                "classification": "TEST_BUG",
                "diagnosis": diagnosis,
                "accepted": True,
                "ast_passed_after": True,
            }
        )

    def _run_reset() -> None:
        if reset_state_cmd:
            subprocess.run(reset_state_cmd, shell=True, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60)

    pw_res = pw_run(spec_path)
    initial_pw = dict(pw_res)
    initial_ab: dict[str, Any] | None = None
    ab_res: dict[str, Any] | None = None
    skip_next_ablation = False
    last_ablation_rollback_feedback = ""

    while True:
        # Phase 0b: Fail closed immediately if Live Playwright or TAO trace observed HTTP 5xx / pageerror on a happy-path goal
        pw_signals = list(pw_res.get("app_bug_signals") or [])
        trace_signals = list((trace_payload or {}).get("app_bug_signals") or [])
        if not expects_error_state:
            cls_pre, cls_pre_reason = classify_playwright_failure(
                str(pw_res.get("stdout") or "") if not pw_res.get("passed") else "",
                str(pw_res.get("stderr") or "") if not pw_res.get("passed") else "",
                trace_payload,
                goal=raw_goal,
                pw_app_bug_signals=pw_signals,
            )
            if cls_pre == "APP_BUG":
                all_bug_sigs = pw_signals or trace_signals
                return {
                    "exit_code": 1,
                    "verdict": "APP_BUG",
                    "app_bug_reason": cls_pre_reason,
                    "classification_reason": cls_pre_reason,
                    "app_bug_signals": all_bug_sigs,
                    "initial_playwright": initial_pw,
                    "final_playwright": pw_res,
                    "initial_ablation": initial_ab,
                    "final_ablation": ab_res,
                    "repair_rounds_used": ast_rounds_used + runtime_rounds_used,
                    "repair_history": repair_history,
                }

        # Phase A: Handle Live Playwright failure
        if not pw_res.get("passed"):
            cls, cls_reason = classify_playwright_failure(
                str(pw_res.get("stdout") or ""),
                str(pw_res.get("stderr") or ""),
                trace_payload,
                goal=raw_goal,
                pw_app_bug_signals=pw_signals,
            )
            if cls == "APP_BUG":
                repair_history.append(
                    {
                        "round": ast_rounds_used + runtime_rounds_used + 1,
                        "trigger": "playwright_fail",
                        "classification": "APP_BUG",
                        "reason": cls_reason,
                        "accepted": False,
                        "verdict_after": "APP_BUG",
                    }
                )
                return {
                    "exit_code": 1,
                    "verdict": "APP_BUG",
                    "app_bug_reason": cls_reason,
                    "classification_reason": cls_reason,
                    "app_bug_signals": pw_signals or trace_signals,
                    "initial_playwright": initial_pw,
                    "final_playwright": pw_res,
                    "initial_ablation": initial_ab,
                    "final_ablation": ab_res,
                    "repair_rounds_used": ast_rounds_used + runtime_rounds_used,
                    "repair_history": repair_history,
                }

            if runtime_rounds_used >= max_repair_rounds:
                return {
                    "exit_code": 1,
                    "verdict": "FAILED_PLAYWRIGHT",
                    "initial_playwright": initial_pw,
                    "final_playwright": pw_res,
                    "initial_ablation": initial_ab,
                    "final_ablation": ab_res,
                    "repair_rounds_used": ast_rounds_used + runtime_rounds_used,
                    "repair_history": repair_history,
                }

            runtime_rounds_used += 1
            total_round_idx = ast_rounds_used + runtime_rounds_used
            orig_bytes = spec_path.read_bytes()
            orig_code = orig_bytes.decode("utf-8")
            err_ctx = f"Playwright failed (rc={pw_res.get('returncode')}):\n{pw_res.get('stdout', '')}\n{pw_res.get('stderr', '')}"
            eff_trace_summary = trace_summary
            if repair_llm_callable is None:
                live_aria = _capture_live_aria_snapshot_sync(
                    str((trace_payload or {}).get("start_url") or origin_url),
                    storage_state_path=storage_state_path,
                )
                if live_aria:
                    eff_trace_summary = f"{trace_summary}\n\nLIVE CHROMIUM ARIA SNAPSHOT:\n{live_aria}"
            ok_guard = False
            guard_errs = []
            diagnosis = ""
            cand_code = ""
            try:
                for _guard_attempt in range(2):
                    diagnosis, cand_code = _request_spec_repair(
                        trigger="playwright_fail",
                        current_spec=orig_code,
                        error_context=err_ctx,
                        trace_summary=eff_trace_summary,
                        llm_callable=repair_llm_callable,
                    )
                    ok_guard, guard_errs, _ = validate_repaired_spec_guardrails(
                        orig_code, cand_code, spec_path, trigger="playwright_fail", env_values=env_values, goal=raw_goal
                    )
                    if ok_guard:
                        break
                    err_ctx = err_ctx + "\n\nPREVIOUS PATCH REJECTED BY GUARDRAIL:\n" + "\n".join(guard_errs)
            except Exception as llm_exc:
                repair_history.append(
                    {
                        "round": total_round_idx,
                        "trigger": "playwright_fail",
                        "classification": "TEST_BUG",
                        "diagnosis": f"Repair LLM error: {llm_exc}",
                        "accepted": False,
                    }
                )
                return {
                    "exit_code": 1,
                    "verdict": "FAILED_PLAYWRIGHT",
                    "initial_playwright": initial_pw,
                    "final_playwright": pw_res,
                    "initial_ablation": initial_ab,
                    "final_ablation": ab_res,
                    "repair_rounds_used": total_round_idx,
                    "repair_history": repair_history,
                }

            if not ok_guard:
                spec_path.write_bytes(orig_bytes)
                enshrined_err = next((e for e in guard_errs if "attempted to enshrine an application error state" in e), "")
                repair_history.append(
                    {
                        "round": total_round_idx,
                        "trigger": "playwright_fail",
                        "classification": "APP_BUG" if enshrined_err else "TEST_BUG",
                        "diagnosis": diagnosis,
                        "accepted": False,
                        "guardrail_errors": guard_errs,
                    }
                )
                if enshrined_err:
                    return {
                        "exit_code": 1,
                        "verdict": "APP_BUG",
                        "app_bug_reason": enshrined_err,
                        "classification_reason": enshrined_err,
                        "initial_playwright": initial_pw,
                        "final_playwright": pw_res,
                        "initial_ablation": initial_ab,
                        "final_ablation": ab_res,
                        "repair_rounds_used": total_round_idx,
                        "repair_history": repair_history,
                    }
                continue

            spec_path.write_text(cand_code, encoding="utf-8")
            _run_reset()
            next_pw = pw_run(spec_path)
            if not next_pw.get("passed"):
                repair_history.append(
                    {
                        "round": total_round_idx,
                        "trigger": "playwright_fail",
                        "classification": "TEST_BUG",
                        "diagnosis": diagnosis,
                        "accepted": True,
                        "playwright_passed_after": False,
                    }
                )
                pw_res = next_pw
                if runtime_rounds_used >= max_repair_rounds:
                    spec_path.write_bytes(orig_bytes)
                continue

            repair_history.append(
                {
                    "round": total_round_idx,
                    "trigger": "playwright_fail",
                    "classification": "TEST_BUG",
                    "diagnosis": diagnosis,
                    "accepted": True,
                    "playwright_passed_after": True,
                }
            )
            pw_res = next_pw
            # Proceed to Phase B (ablation) if enabled

        # Phase B: Live Playwright passed; run Per-Action Ablation if requested
        if not verify_ablation:
            return {
                "exit_code": 0,
                "verdict": "PASSED",
                "initial_playwright": initial_pw,
                "final_playwright": pw_res,
                "initial_ablation": initial_ab,
                "final_ablation": ab_res,
                "repair_rounds_used": ast_rounds_used + runtime_rounds_used,
                "repair_history": repair_history,
            }

        if not skip_next_ablation or ab_res is None:
            _run_reset()
            _audit("ABLATION_GATE", "standalone_ablation_gate.py::run_standalone_ablation_gate", "start", detail=f"spec={spec_path.name}")
            ab_res = ab_run(spec_path)
            if initial_ab is None:
                initial_ab = dict(ab_res)
        skip_next_ablation = False

        verdict_up = str(ab_res.get("verdict") or "").upper()
        if verdict_up == "KILLED":
            _audit("ABLATION_GATE", "standalone_ablation_gate.py::run_standalone_ablation_gate", "pass", detail=f"KILLED {ab_res.get('killed_count')}/{ab_res.get('mutants_run')}")
            return {
                "exit_code": 0,
                "verdict": "PASSED",
                "initial_playwright": initial_pw,
                "final_playwright": pw_res,
                "initial_ablation": initial_ab,
                "final_ablation": ab_res,
                "repair_rounds_used": ast_rounds_used + runtime_rounds_used,
                "repair_history": repair_history,
            }

        # Fix 4A: When Ablation Gate returns BASELINE_FAILED due to a Playwright TimeoutError (cold hydration / modal timing race),
        # route it into the bounded repair loop instead of exiting INFRA_ERROR with 0 repairs.
        gate_timeout_err = _extract_gate_baseline_timeout_error(ab_res) if verdict_up == "INFRA_ERROR" else None
        if gate_timeout_err and runtime_rounds_used < max_repair_rounds:
            _audit("ABLATION_GATE", "v4_repair_loop.py::run_v4_verify_and_repair_loop", "retry", detail=f"BASELINE_FAILED timeout routed to repair: {gate_timeout_err[:160]}")
            pw_res = {
                "passed": False,
                "returncode": 1,
                "stdout": f"Ablation Gate baseline timed out (hydration/modal readiness race):\n{gate_timeout_err}",
                "stderr": "",
                "app_bug_signals": [],
            }
            continue

        _audit("ABLATION_GATE", "standalone_ablation_gate.py::run_standalone_ablation_gate", "fail", detail=f"verdict={verdict_up} killed={ab_res.get('killed_count')}/{ab_res.get('mutants_run')}")
        if runtime_rounds_used >= max_repair_rounds or verdict_up not in ("SURVIVED",):
            return {
                "exit_code": 1,
                "verdict": verdict_up or "FAILED_ABLATION",
                "initial_playwright": initial_pw,
                "final_playwright": pw_res,
                "initial_ablation": initial_ab,
                "final_ablation": ab_res,
                "repair_rounds_used": ast_rounds_used + runtime_rounds_used,
                "repair_history": repair_history,
            }

        # Bounded Ablation Tightening Repair (with 1 immediate guardrail-feedback retry + final page aria_snapshot)
        runtime_rounds_used += 1
        total_round_idx = ast_rounds_used + runtime_rounds_used
        orig_bytes = spec_path.read_bytes()
        orig_code = orig_bytes.decode("utf-8")
        orig_action_count = count_spec_actions(orig_code)
        surv = ab_res.get("survived_mutations") or []
        err_ctx = (
            f"Per-Action Ablation verdict={verdict_up} "
            f"(killed={ab_res.get('killed_count')}/{ab_res.get('mutants_run')}, score={ab_res.get('post_hardening_score')}):\n"
            + json.dumps(surv[:8], indent=2, ensure_ascii=False)
            + f"\n\nMANDATORY ACTION PRESERVATION: Copy ALL {orig_action_count} existing action lines verbatim—do NOT delete, merge, "
            "or simplify any existing click/fill/check/select/press line. ONLY add web-first `expect(...)` assertions for the surviving actions."
        )
        if last_ablation_rollback_feedback:
            err_ctx += f"\n\nPREVIOUS ROUND FEEDBACK:\n{last_ablation_rollback_feedback}"
            last_ablation_rollback_feedback = ""

        ab_trace_summary = trace_summary
        final_sg_id, final_sg_aria = _extract_final_subgoal_aria_snapshot(trace_payload)
        if final_sg_aria:
            ab_trace_summary = (
                f"{trace_summary}\n\nFINAL PAGE ARIA SNAPSHOT ({final_sg_id} — EXACT ECHOED CONFIRMATION VALUES):\n"
                f"{final_sg_aria}"
            )

        ok_guard = False
        guard_errs: list[str] = []
        diagnosis = ""
        cand_code = ""
        guardrail_retries = 0
        try:
            for guard_attempt in range(2):
                diagnosis, cand_code = _request_spec_repair(
                    trigger="ablation_survived",
                    current_spec=orig_code,
                    error_context=err_ctx,
                    trace_summary=ab_trace_summary,
                    llm_callable=repair_llm_callable,
                )
                ok_guard, guard_errs, _ = validate_repaired_spec_guardrails(
                    orig_code, cand_code, spec_path, trigger="ablation_survived", env_values=env_values, goal=raw_goal
                )
                if ok_guard:
                    break
                if guard_attempt == 0:
                    guardrail_retries += 1
                    err_ctx = (
                        err_ctx
                        + "\n\nREJECTED BY ANTI-CHEAT GUARDRAIL:\n"
                        + "\n".join(guard_errs)
                        + f"\nCopy ALL {orig_action_count} existing action lines verbatim—do NOT delete, merge, or simplify "
                        "any existing click/fill/check/select/press line. ONLY add web-first `expect(...)` assertions at the end for the surviving actions."
                    )
        except Exception as llm_exc:
            repair_history.append(
                {
                    "round": total_round_idx,
                    "trigger": "ablation_survived",
                    "classification": "TEST_BUG",
                    "diagnosis": f"Repair LLM error: {llm_exc}",
                    "accepted": False,
                    "guardrail_retries": guardrail_retries,
                }
            )
            return {
                "exit_code": 1,
                "verdict": verdict_up,
                "initial_playwright": initial_pw,
                "final_playwright": pw_res,
                "initial_ablation": initial_ab,
                "final_ablation": ab_res,
                "repair_rounds_used": total_round_idx,
                "repair_history": repair_history,
            }

        if not ok_guard:
            spec_path.write_bytes(orig_bytes)
            enshrined_err = next((e for e in guard_errs if "attempted to enshrine an application error state" in e), "")
            repair_history.append(
                {
                    "round": total_round_idx,
                    "trigger": "ablation_survived",
                    "classification": "APP_BUG" if enshrined_err else "TEST_BUG",
                    "diagnosis": diagnosis,
                    "accepted": False,
                    "guardrail_retries": guardrail_retries,
                    "guardrail_errors": guard_errs,
                }
            )
            if enshrined_err:
                return {
                    "exit_code": 1,
                    "verdict": "APP_BUG",
                    "app_bug_reason": enshrined_err,
                    "classification_reason": enshrined_err,
                    "initial_playwright": initial_pw,
                    "final_playwright": pw_res,
                    "initial_ablation": initial_ab,
                    "final_ablation": ab_res,
                    "repair_rounds_used": total_round_idx,
                    "repair_history": repair_history,
                }
            if runtime_rounds_used < max_repair_rounds:
                skip_next_ablation = True
                last_ablation_rollback_feedback = "Previous round rejected by guardrail: " + "; ".join(guard_errs)
                continue
            return {
                "exit_code": 1,
                "verdict": verdict_up,
                "initial_playwright": initial_pw,
                "final_playwright": pw_res,
                "initial_ablation": initial_ab,
                "final_ablation": ab_res,
                "repair_rounds_used": total_round_idx,
                "repair_history": repair_history,
            }

        spec_path.write_text(cand_code, encoding="utf-8")
        _run_reset()
        recheck_pw = pw_run(spec_path)
        if not recheck_pw.get("passed"):
            # Rollback byte-exact if tightening broke baseline Playwright
            spec_path.write_bytes(orig_bytes)
            pw_fail_snippet = ((recheck_pw.get("stdout") or "") + "\n" + (recheck_pw.get("stderr") or ""))[-600:].strip()
            repair_history.append(
                {
                    "round": total_round_idx,
                    "trigger": "ablation_survived",
                    "classification": "TEST_BUG",
                    "diagnosis": diagnosis,
                    "accepted": False,
                    "guardrail_retries": guardrail_retries,
                    "rolled_back": True,
                    "reason": "Tightened spec failed Live Playwright; rolled back byte-exact.",
                }
            )
            if runtime_rounds_used < max_repair_rounds:
                skip_next_ablation = True
                last_ablation_rollback_feedback = (
                    f"Tightened spec failed Live Playwright and was rolled back:\n{pw_fail_snippet}"
                )
                continue
            return {
                "exit_code": 1,
                "verdict": verdict_up,
                "initial_playwright": initial_pw,
                "final_playwright": pw_res,
                "initial_ablation": initial_ab,
                "final_ablation": ab_res,
                "repair_rounds_used": total_round_idx,
                "repair_history": repair_history,
            }

        pw_res = recheck_pw
        repair_history.append(
            {
                "round": total_round_idx,
                "trigger": "ablation_survived",
                "classification": "TEST_BUG",
                "diagnosis": diagnosis,
                "accepted": True,
                "guardrail_retries": guardrail_retries,
                "playwright_passed_after": True,
            }
        )
        # Loop back to re-run Per-Action Ablation on the tightened spec
