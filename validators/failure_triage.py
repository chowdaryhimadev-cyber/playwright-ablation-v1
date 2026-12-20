"""Structured failure triage, read-only locator-drift suggestions, and quarantine ledger."""
from __future__ import annotations

import difflib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_AUTH_EXPIRED_RE = re.compile(
    r"(?:AUTH_SESSION_EXPIRED|401\s+Unauthorized|status\s+401|redirected\s+to\s+[^\n]*(?:login|signin|auth))",
    re.I,
)
_INFRA_TIMEOUT_RE = re.compile(
    r"(?:browserType\.launch|Executable doesn't exist|Target page, context or browser has been closed|"
    r"ERR_CONNECTION_REFUSED|ERR_NAME_NOT_RESOLVED|ECONNREFUSED|ENOTFOUND|ETIMEDOUT|EAI_AGAIN|"
    r"429\s+Too\s+Many\s+Requests|too\s+many\s+requests|rate\s*limit|captcha|verify you are human|"
    r"setup_cmd failed|SETUP_CMD_FAILED|Ablated run timed out|TimeoutExpired|SIGKILL|SIGTERM)",
    re.I,
)
_APP_REGRESSION_RE = re.compile(
    r"(?:Backend HTTP 5xx regression detected|\[QA_APP_REGRESSION_5XX\]|same_origin_mutation_[A-Z]+_5\d{2})",
    re.I,
)
_LOCATOR_DRIFT_RE = re.compile(
    r"(?:strict mode violation|waiting for locator|waiting for getBy\w+|"
    r"locator\.(?:click|fill|press|check|uncheck|selectOption|hover):\s*Timeout|"
    r"resolved to \d+ elements|element\(s\) not found)",
    re.I,
)
_ASSERTION_RE = re.compile(
    r"(?:expect\([^\n]+\)\.(?:not\.)?[a-zA-Z]+\(|Expected:\s|Received:\s|toBeVisible|toHaveText|toHaveValue|toContainText|toBeEnabled|toBeChecked)",
    re.I,
)
_AX_LINE_RE = re.compile(
    r"""^\s*-\s+([a-zA-Z0-9_-]+)\s+"([^"]+)"(?:\s+\[ref=([^\]]+)\])?"""
)


def _is_app_regression_network_entry(entry: Any, combined_lower: str) -> bool:
    if not isinstance(entry, dict):
        return False
    try:
        status = int(entry.get("status") or 0)
    except (TypeError, ValueError):
        return False
    if not (500 <= status <= 599):
        return False
    if str(entry.get("origin_class") or "") != "same_origin":
        return False
    reason = str(entry.get("reason") or "")
    return bool(
        entry.get("after_step_k")
        or entry.get("app_regression")
        or "same_origin_mutation" in reason
        or "same_origin_fetch" in reason
        or "same_origin_xhr" in reason
        or "same_origin_document" in reason
        or "5xx" in combined_lower
        or "app_regression" in combined_lower
    )


def classify_failure(
    stderr: str,
    stdout: str,
    network_fatal_errors: list[dict[str, Any]] | None = None,
    auth_state: str | None = None,
    setup_exit_code: int | None = None,
) -> dict[str, Any]:
    """Classify a Playwright failure into an explicit root-cause category without auto-patching."""
    combined = f"{stdout or ''}\n{stderr or ''}".strip()
    combined_lower = combined.lower()
    snippet = combined[-300:] if len(combined) > 300 else combined
    net_fatals = network_fatal_errors or []

    # 1. auth_expired
    has_401_mutation = any(
        isinstance(e, dict)
        and int(e.get("status") or 0) == 401
        and str(e.get("origin_class") or "") == "same_origin"
        for e in net_fatals
    )
    if (auth_state or "").lower() == "expired" or has_401_mutation or _AUTH_EXPIRED_RE.search(combined):
        return {
            "category": "auth_expired",
            "confidence": "high",
            "evidence_snippet": snippet,
            "recommended_action": "Refresh --storage-state session JSON and re-run.",
        }

    # 2. infra_timeout (429 rate-limit, unreachable host/DNS/timeout, browser launch, setup_cmd failure)
    has_429_event = any(
        isinstance(e, dict) and str(e.get("status") or "").isdigit() and int(e.get("status") or 0) == 429
        for e in net_fatals
    )
    if (setup_exit_code is not None and setup_exit_code != 0) or has_429_event or _INFRA_TIMEOUT_RE.search(combined):
        return {
            "category": "infra_timeout",
            "confidence": "high",
            "evidence_snippet": snippet,
            "recommended_action": "Check browser launch, server availability, or setup_cmd exit status.",
        }

    # 3. app_regression (same-origin HTTP 5xx regression detected during/after workflow interaction)
    app_reg_entries = [e for e in net_fatals if _is_app_regression_network_entry(e, combined_lower)]
    if _APP_REGRESSION_RE.search(combined) or app_reg_entries:
        ev_snip = snippet
        if not ev_snip and app_reg_entries:
            first_reg = app_reg_entries[0]
            ev_snip = f"{first_reg.get('method', '')} {first_reg.get('url', '')} -> {first_reg.get('status', '')}".strip()
        return {
            "category": "app_regression",
            "confidence": "high",
            "evidence_snippet": ev_snip,
            "recommended_action": "Investigate same-origin HTTP 5xx application regression triggered by user workflow.",
        }

    # 4. network_fatal
    if net_fatals:
        first_err = net_fatals[0]
        return {
            "category": "network_fatal",
            "confidence": "high",
            "evidence_snippet": f"{first_err.get('method', '')} {first_err.get('url', '')} -> {first_err.get('status', '')}",
            "recommended_action": "Investigate same-origin API error before modifying test assertions.",
        }

    # 4. locator_drift (check before assertion_regression if locator lookup itself timed out or violated strict mode)
    if _LOCATOR_DRIFT_RE.search(combined):
        return {
            "category": "locator_drift",
            "confidence": "high",
            "evidence_snippet": snippet,
            "recommended_action": "Inspect drift_suggestions against the updated DOM/ARIA tree and re-compile deliberately.",
        }

    # 5. assertion_regression
    if _ASSERTION_RE.search(combined):
        return {
            "category": "assertion_regression",
            "confidence": "high",
            "evidence_snippet": snippet,
            "recommended_action": "Verify whether the application regressed or expected workflow state changed.",
        }

    return {
        "category": "unknown",
        "confidence": "low",
        "evidence_snippet": snippet,
        "recommended_action": "Inspect full Playwright output and trace logs.",
    }


def suggest_locator_candidates(
    missing_target: str,
    snapshot_text: str,
    *,
    max_candidates: int = 3,
) -> list[dict[str, Any]]:
    """Read-only locator-drift suggestions ranked by difflib + token overlap (zero LLM calls)."""
    query = (missing_target or "").strip().lower()
    if not query or not snapshot_text:
        return []
    query_tokens = set(re.findall(r"[a-z0-9]+", query))
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for line in snapshot_text.splitlines():
        m = _AX_LINE_RE.match(line)
        if not m:
            continue
        role, name, ref = m.group(1), m.group(2).strip(), m.group(3) or ""
        key = (role.lower(), name.lower())
        if key in seen:
            continue
        seen.add(key)

        name_low = name.lower()
        seq_ratio = difflib.SequenceMatcher(None, query, name_low).ratio()
        name_tokens = set(re.findall(r"[a-z0-9]+", name_low))
        union = query_tokens | name_tokens
        tok_overlap = (len(query_tokens & name_tokens) / len(union)) if union else 0.0
        score = round(0.6 * seq_ratio + 0.4 * tok_overlap, 4)
        if score > 0.15:
            candidates.append(
                {
                    "role": role,
                    "name": name,
                    "ref": ref,
                    "score": score,
                    "suggested_locator": f"page.getByRole({role!r}, {{ name: {name!r} }})",
                }
            )

    candidates.sort(key=lambda c: (-c["score"], c["role"], c["name"]))
    return candidates[:max_candidates]


def record_quarantine_entry(
    quarantine_file: Path | str,
    *,
    spec_path: str,
    failure_category: str,
    flaky: bool = True,
) -> dict[str, Any]:
    """Update and persist the JSON quarantine ledger keyed by normalized spec path."""
    qpath = Path(quarantine_file)
    qpath.parent.mkdir(parents=True, exist_ok=True)
    ledger: dict[str, Any] = {}
    if qpath.exists():
        try:
            loaded = json.loads(qpath.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                ledger = loaded
        except Exception:
            ledger = {}

    key = str(spec_path).replace("\\", "/")
    prev = ledger.get(key) if isinstance(ledger.get(key), dict) else {}
    entry = {
        "spec": key,
        "last_seen": datetime.now(timezone.utc).isoformat(),
        "failure_category": failure_category,
        "flaky_count": int(prev.get("flaky_count", 0)) + (1 if flaky else 0),
        "total_runs": int(prev.get("total_runs", 0)) + 1,
    }
    ledger[key] = entry
    qpath.write_text(json.dumps(ledger, indent=2, sort_keys=True), encoding="utf-8")
    return entry
