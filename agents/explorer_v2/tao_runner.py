"""Scoped Think-Act-Observe (TAO) Runner driven purely by XRayObserver text telemetry."""

from __future__ import annotations

import inspect
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from agents.explorer_v2.xray_observer import (
    DialogEvent,
    NetworkResponseEvent,
    PageErrorEvent,
    PageTelemetryTracker,
    StepTelemetry,
    XRayDiff,
    XRayElement,
    XRaySnapshot,
    capture_som_screenshot_base64,
    capture_xray_snapshot,
    compute_xray_diff,
    diagnose_click_interception,
    diagnose_zero_delta_click,
    format_for_llm,
    is_same_registrable_origin,
    resolve_xray_locator,
)
from schemas.execution_plan import Postcondition, SubGoal, TestContract

TAOActionType = Literal[
    "click",
    "click_xy",
    "fill",
    "select",
    "press",
    "scroll",
    "reload",
    "go_back",
    "navigate",
    "subgoal_done",
    "subgoal_blocked",
]

_ENV_TOKEN_RE = re.compile(r"^\$\{ENV:([A-Za-z_][A-Za-z0-9_]*)\}$")
_UNIQUE_SLUG_TOKEN = "{{unique_slug}}"
_GOAL_EXPECTS_ERROR_RE = re.compile(
    r"\b(?:"
    r"error(?:\s+(?:message|banner|alert|state|page|toast|response))?"
    r"|fail(?:s|ed|ure|ing)?"
    r"|invalid"
    r"|denied"
    r"|rejected?"
    r"|unauthorized"
    r"|forbidden"
    r"|wrong\s+(?:password|credentials?|username|email|login)"
    r"|incorrect\s+(?:password|credentials?|username|email|login)"
    r"|500|502|503|504|5xx|400|401|403|404|422"
    r"|internal\s+server\s+error"
    r"|crash(?:es|ed)?"
    r"|exception"
    r")\b",
    re.IGNORECASE,
)


def _goal_expects_error_state(goal: str) -> bool:
    """Return True ONLY when a plain-English goal explicitly asks to verify an error/5xx/rejection state."""
    return bool(_GOAL_EXPECTS_ERROR_RE.search(goal or ""))


goal_expects_error_state = _goal_expects_error_state


def _contract_expects_error_state(contract: TestContract) -> bool:
    """Return True when the contract's goal or postconditions explicitly expect an error/4xx/5xx state."""
    if _goal_expects_error_state(contract.raw_goal):
        return True
    for sg in contract.subgoals:
        for pc in sg.postconditions:
            if pc.kind == "error_displayed":
                return True
            if pc.kind == "network_status" and any(
                re.search(r"\b[45]\d{2}\b", str(sig)) for sig in (pc.expected_signals or [])
            ):
                return True
    return False


def _extract_step_app_bug_signals(
    tel: StepTelemetry | None,
    *,
    subgoal_id: str,
    page_url: str = "",
    phase: str = "ACTION",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract live HTTP >= 500 and origin-aware `pageerror` events.

    Returns `(app_bug_signals, ignored_third_party_pageerrors)`:
      - First-party HTTP >= 500 responses ALWAYS trigger `APP_BUG` at any phase.
      - First-party uncaught `pageerror`s OR post-action `pageerror`s (`phase != "INIT"`) trigger `APP_BUG`.
      - Third-party or unknown-origin `pageerror`s at `INIT` (before any user action) are logged to
        `ignored_third_party_pageerrors` and do NOT abort exploration.
    """
    if tel is None:
        return [], []
    signals: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []
    for resp in tel.responses:
        if int(resp.status) >= 500:
            resp_url = str(resp.url or resp.path)
            is_fp = is_same_registrable_origin(resp_url, page_url) if (resp.url and page_url) else True
            if is_fp or phase != "INIT":
                signals.append(
                    {
                        "kind": "http_5xx",
                        "status": int(resp.status),
                        "method": str(resp.method).upper(),
                        "path": str(resp.path),
                        "url": resp_url,
                        "is_first_party": is_fp,
                        "phase": phase,
                        "subgoal_id": subgoal_id,
                    }
                )
    pe_events = list(getattr(tel, "page_error_events", None) or [])
    if pe_events:
        for pev in pe_events:
            msg = str(pev.message or "").strip()
            if not msg:
                continue
            entry = {
                "kind": "pageerror",
                "message": msg[:300],
                "stack": str(pev.stack or "")[:1200],
                "script_url": str(pev.script_url or ""),
                "is_first_party": bool(pev.is_first_party),
                "phase": phase,
                "url": page_url,
                "subgoal_id": subgoal_id,
            }
            if phase == "INIT" and not pev.is_first_party:
                ignored.append(entry)
            else:
                signals.append(entry)
    else:
        for perr in tel.page_errors:
            msg = str(perr or "").strip()
            if not msg:
                continue
            entry = {
                "kind": "pageerror",
                "message": msg[:300],
                "stack": "",
                "script_url": "",
                "is_first_party": False,
                "phase": phase,
                "url": page_url,
                "subgoal_id": subgoal_id,
            }
            if phase == "INIT":
                ignored.append(entry)
            else:
                signals.append(entry)
    return signals, ignored


_BOT_WALL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:captcha\s+image\s+challenge|audio\s+captcha|incorrect\s+captcha|solve\s+(?:the\s+)?captcha)\b", re.IGNORECASE),
    re.compile(r"\benter\s+the\s+characters\s+seen\s+in\s+the\s+image\b", re.IGNORECASE),
    re.compile(r"\b(?:verify|confirm)\s+(?:that\s+)?you\s+are\s+(?:a\s+)?human\b", re.IGNORECASE),
    re.compile(r"\bchecking\s+if\s+the\s+site\s+connection\s+is\s+secure\b", re.IGNORECASE),
    re.compile(r"\b(?:security|bot)\s+challenge\b.*\b(?:captcha|human|robot)\b", re.IGNORECASE | re.DOTALL),
)


def _detect_bot_wall_challenge(aria_snapshot: str, title: str = "") -> str | None:
    """Return the matched anti-bot / CAPTCHA challenge indicator if present in live ARIA/title, else None."""
    blob = f"{title or ''}\n{aria_snapshot or ''}"
    for pat in _BOT_WALL_PATTERNS:
        m = pat.search(blob)
        if m:
            return m.group(0).strip()[:160]
    return None


def _format_app_bug_reason(signals: list[dict[str, Any]]) -> str:
    """Build a concise, deterministic human-readable APP_BUG reason string from captured signals."""
    if not signals:
        return "Application returned HTTP 5xx or uncaught runtime pageerror."
    first = signals[0]
    if first.get("kind") == "http_5xx":
        return f"HTTP {first.get('status')} on {first.get('method', 'REQUEST')} {first.get('url') or first.get('path', '')}".strip()
    return f"Uncaught pageerror: {str(first.get('message') or 'runtime exception')[:180]}"
_EDITABLE_ROLES: frozenset[str] = frozenset({"textbox", "searchbox", "spinbutton", "combobox"})
_CONTENT_EVIDENCE_ROLES: frozenset[str] = frozenset({"text", "heading", "alert", "status", "cell", "columnheader"})
_GENERIC_PLACEHOLDER_SIGNALS: frozenset[str] = frozenset(
    {"product", "item", "result", "record", "entry", "order", "value", "entity", "name", "title", "message", "text", "confirmation", "details"}
)
_ELEMENT_STATE_INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {"combobox", "listbox", "checkbox", "radio", "switch", "textbox", "searchbox", "spinbutton", "button", "link", "dialog", "alertdialog", "table"}
)
_ROLE_SYNONYMS: dict[str, tuple[str, ...]] = {
    "combobox": ("dropdown", "select", "combobox", "picker"),
    "listbox": ("dropdown", "select", "listbox"),
    "textbox": ("input", "field", "textbox", "textarea"),
    "searchbox": ("search", "input", "field", "searchbox"),
    "spinbutton": ("quantity", "number", "spinbutton", "input"),
    "checkbox": ("checkbox", "check", "toggle"),
    "radio": ("radio", "option"),
    "button": ("button", "btn", "submit"),
    "link": ("link", "tab"),
    "dialog": ("dialog", "modal", "popup", "drawer"),
    "alertdialog": ("dialog", "modal", "alert"),
    "table": ("table", "grid"),
}
_DOM_ACTION_TIMEOUT_MS = 8000
_NAV_ACTION_TIMEOUT_MS = 15000


def _normalize_option_text(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (raw or "").lower())


async def _select_option_smart(
    loc: Any,
    requested_val: str,
    *,
    timeout_ms: int = _DOM_ACTION_TIMEOUT_MS,
) -> tuple[bool, str, str | None]:
    """Select an option on `<select>` with unambiguous normalized-label recovery.

    Returns `(ok, actual_dom_label, error_detail)`.
    """
    req = (requested_val or "").strip()
    try:
        raw_options: list[dict[str, str]] = await loc.evaluate(
            """el => Array.from(el.options || [])
                .filter(o => !o.hidden && (!o.disabled || o.selected))
                .map(o => ({
                  label: (o.text || o.label || '').replace(/\\s+/g, ' ').trim(),
                  value: (o.value || '').replace(/\\s+/g, ' ').trim(),
                }))
                .filter(o => o.label || o.value)""",
            timeout=timeout_ms,
        )
    except Exception as exc:
        first_line = str(exc).splitlines()[0][:240] if str(exc) else type(exc).__name__
        return False, req, f"select_option inspect failed: {type(exc).__name__}: {first_line}"

    # 1. Exact label or value match
    for opt in raw_options:
        if opt["label"] == req or opt["value"] == req:
            chosen = opt["label"] or opt["value"]
            try:
                if opt["label"]:
                    await loc.select_option(label=opt["label"], timeout=timeout_ms)
                else:
                    await loc.select_option(value=opt["value"], timeout=timeout_ms)
                return True, chosen, None
            except Exception as exc:
                first_line = str(exc).splitlines()[0][:240] if str(exc) else type(exc).__name__
                return False, req, f"select_option failed: {type(exc).__name__}: {first_line}"

    # 2. Unambiguous normalized match (case-insensitive, ignoring whitespace & punctuation)
    norm_req = _normalize_option_text(req)
    norm_matches = [
        opt
        for opt in raw_options
        if norm_req
        and (_normalize_option_text(opt["label"]) == norm_req or _normalize_option_text(opt["value"]) == norm_req)
    ]
    if len(norm_matches) == 1:
        matched = norm_matches[0]
        chosen = matched["label"] or matched["value"]
        try:
            if matched["label"]:
                await loc.select_option(label=matched["label"], timeout=timeout_ms)
            else:
                await loc.select_option(value=matched["value"], timeout=timeout_ms)
            return True, chosen, None
        except Exception as exc:
            first_line = str(exc).splitlines()[0][:240] if str(exc) else type(exc).__name__
            return False, req, f"select_option failed: {type(exc).__name__}: {first_line}"

    avail = [opt["label"] or opt["value"] for opt in raw_options[:25]]
    return (
        False,
        req,
        f"Option {req!r} not found in dropdown. Choose one of the exact available options: {json.dumps(avail, ensure_ascii=False)}",
    )


class TAOAction(BaseModel):
    """Typed action returned by a TAODecider on each TAO turn."""

    model_config = ConfigDict(extra="forbid")

    action: TAOActionType
    node_id: str | None = None
    value: str | None = None
    key: str | None = None
    x: int | None = None
    y: int | None = None
    direction: Literal["down", "up", "top", "bottom"] | None = None
    url: str | None = None
    evidence_node_ids: list[str] = Field(default_factory=list)
    reasoning: str = ""
    reason: str = ""


@dataclass
class TAODeciderContext:
    """Scoped context passed to a TAODecider for one turn inside one SubGoal."""

    subgoal: SubGoal
    snapshot: XRaySnapshot
    last_diff: XRayDiff | None
    last_telemetry: StepTelemetry | None
    formatted_observation: str
    completed_subgoals: list[str] = field(default_factory=list)
    subgoal_actions_taken: list[str] = field(default_factory=list)
    step_in_subgoal: int = 0
    remaining_actions: int = 5
    recoverable_feedback: str = ""
    last_vision_recovery: str = ""
    blocked_actions: list[str] = field(default_factory=list)
    raw_goal: str = ""


TAODecider = Callable[[TAODeciderContext], TAOAction | Awaitable[TAOAction]]


class ExecutedTAOStep(BaseModel):
    """1:1 record of a live-verified UI or browser action executed during TAO."""

    model_config = ConfigDict(extra="forbid")

    step_index: int = Field(ge=1)
    subgoal_id: str
    action: Literal["click", "click_xy", "fill", "select", "press", "scroll", "reload", "go_back", "navigate"]
    locator_spec: str | None = None
    element_role: str | None = None
    element_name: str | None = None
    element_zone: str | None = None
    element_name_source: str | None = None
    element_test_id: str | None = None
    element_test_id_attr: str | None = None
    element_css_fallback: str | None = None
    input_template: str | None = None
    secret_env_var: str | None = None
    runtime_var_name: str | None = None
    key: str | None = None
    direction: str | None = None
    url: str | None = None
    before_url: str = ""
    after_url: str = ""
    has_meaningful_delta: bool = True
    telemetry_statuses: list[dict[str, Any]] = Field(default_factory=list)
    dialogs_handled: list[dict[str, str]] = Field(default_factory=list)


TAOTurnOutcome = Literal[
    "ok",
    "recoverable_error",
    "postcondition_missing",
    "loop_broken",
    "subgoal_done",
    "subgoal_blocked",
    "budget_exhausted",
    "llm_error",
]


class TAOTurnRecord(BaseModel):
    """Forensic flight-recorder snapshot of one TAO loop iteration."""

    model_config = ConfigDict(extra="forbid")

    subgoal_id: str
    turn_index: int = Field(ge=1)
    max_actions: int
    url_before: str
    title_before: str
    visible_count: int
    excluded_hidden_count: int
    excluded_occluded_count: int
    visible_sample: list[str] = Field(default_factory=list)
    raw_action: dict[str, Any] = Field(default_factory=dict)
    resolved_locator: str | None = None
    outcome: TAOTurnOutcome
    error_detail: str | None = None
    url_after: str | None = None
    diff_summary: dict[str, Any] = Field(default_factory=dict)
    telemetry_summary: dict[str, Any] = Field(default_factory=dict)
    vision_fallback_used: bool = False
    vision_trigger: Literal["loop_broken", "repeated_error", "zero_delta", "budget_warning", "subgoal_blocked"] | None = None


class TAOExecutionTrace(BaseModel):
    """Complete typed execution trace handed off from TAORunner to v4 Contract Compiler."""

    model_config = ConfigDict(extra="forbid")

    contract: TestContract
    steps: list[ExecutedTAOStep] = Field(default_factory=list)
    runtime_vars: dict[str, dict[str, Any]] = Field(default_factory=dict)
    subgoal_statuses: dict[str, str] = Field(default_factory=dict)
    all_passed: bool = False
    failure_reason: str | None = None
    loop_breaker_triggered: bool = False
    recoverable_errors: list[str] = Field(default_factory=list)
    turn_records: list[TAOTurnRecord] = Field(default_factory=list)
    subgoal_outcomes: list[dict[str, Any]] = Field(default_factory=list)
    subgoal_aria_snapshots: dict[str, str] = Field(default_factory=dict)
    vision_fallbacks_used: int = 0
    app_bug_detected: bool = False
    app_bug_reason: str | None = None
    app_bug_signals: list[dict[str, Any]] = Field(default_factory=list)
    ignored_third_party_pageerrors: list[dict[str, Any]] = Field(default_factory=list)
    last_failed_pc: dict[str, Any] | None = None
    bot_wall_detected: bool = False
    bot_wall_reason: str | None = None
    bot_wall_phase: str | None = None
    bot_wall_aria_excerpt: str | None = None


class LLMTAODecider:
    """Production text-first LLM decider operating strictly on XRayObserver telemetry (zero screenshots)."""

    def __init__(self, llm_callable: Callable[[str], str] | None = None) -> None:
        self._llm_callable = llm_callable

    def __call__(self, ctx: TAODeciderContext) -> TAOAction:
        pcs_json = json.dumps(
            [
                {
                    "id": pc.id,
                    "kind": pc.kind,
                    "description": pc.description,
                    "expected_signals": pc.expected_signals,
                    "required": pc.required,
                }
                for pc in ctx.subgoal.postconditions
            ],
            ensure_ascii=False,
        )
        prompt = (
            "You are a deterministic QA execution agent completing ONE focused SubGoal using text telemetry ONLY.\n"
            + (f"OVERALL WORKFLOW GOAL: {ctx.raw_goal}\n" if ctx.raw_goal else "")
            + f"CURRENT SUBGOAL: {ctx.subgoal.id} ({ctx.subgoal.kind}) — {ctx.subgoal.intent}\n"
            f"INPUTS: {json.dumps(ctx.subgoal.inputs, ensure_ascii=False)}\n"
            f"POSTCONDITIONS: {pcs_json}\n"
            f"REMAINING ACTION BUDGET: {ctx.remaining_actions}\n"
            f"COMPLETED PRIOR SUBGOALS: {json.dumps(ctx.completed_subgoals, ensure_ascii=False)}\n"
            f"ACTIONS TAKEN IN THIS SUBGOAL: {json.dumps(ctx.subgoal_actions_taken, ensure_ascii=False)}\n"
            + (f"LAST_VISION_RECOVERY: {ctx.last_vision_recovery}\n" if ctx.last_vision_recovery else "")
            + (
                f"BLOCKED (already caused zero-delta or already filled — do NOT repeat): {json.dumps(ctx.blocked_actions, ensure_ascii=False)}\n"
                if ctx.blocked_actions
                else ""
            )
            + (f"CORRECTIVE FEEDBACK: {ctx.recoverable_feedback}\n" if ctx.recoverable_feedback else "")
            + "\nCURRENT X-RAY OBSERVATION:\n"
            + ctx.formatted_observation
            + "\n\nRULES:\n"
            "- Inspect `value=\"\"` on editable inputs carefully: if an input has `value=\"\"`, it is currently EMPTY and must be filled before submitting.\n"
            "- Elements tagged `{offscreen=\"below\"}` or `{offscreen=\"above\"}` can be clicked/filled directly (auto-scrolled), or you may scroll using `{\"action\":\"scroll\",\"direction\":\"down|up|top|bottom\"}`.\n"
            "- Use exact template tokens like ${ENV:TEST_PASSWORD}, ${ENV:TEST_INVALID_PASSWORD}, or {{unique_slug}} from INPUTS when filling secrets or unique names.\n"
            "- Respond with ONLY a valid JSON object matching one of:\n"
            '{"action":"click","node_id":"x1"}\n'
            '{"action":"fill","node_id":"x2","value":"..."}\n'
            '{"action":"select","node_id":"x3","value":"..."}\n'
            '{"action":"press","key":"Enter"}\n'
            '{"action":"scroll","direction":"down"}\n'
            '{"action":"reload"}\n'
            '{"action":"go_back"}\n'
            '{"action":"navigate","url":"/path"}\n'
            '{"action":"subgoal_done","evidence_node_ids":["x4"],"reasoning":"..."}\n'
            '{"action":"subgoal_blocked","reason":"..."}\n'
        )
        if self._llm_callable is None:
            from utils.llm_client import call_llm

            raw = call_llm(prompt)
        else:
            raw = self._llm_callable(prompt)
        text = (raw or "").strip()
        if text.startswith("```"):
            parts = text.split("```")
            if len(parts) >= 2:
                text = parts[1].strip()
                if text.lower().startswith("json"):
                    text = text[4:].strip()
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            text = text[start : end + 1]
        return TAOAction.model_validate(json.loads(text))


def _derive_slug_prefix(template: str) -> str:
    head = template.split(_UNIQUE_SLUG_TOKEN, 1)[0]
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", head).strip("-_")
    return cleaned or "qa"


def _resolve_input_value(
    raw_value: str,
    *,
    env_values: dict[str, str],
    run_slug: str,
    runtime_vars: dict[str, dict[str, Any]],
) -> tuple[str, str, str | None, str | None]:
    """Resolve runtime value for Chromium while preserving safe templates for codegen.

    Returns `(resolved_live_value, sanitized_template, secret_env_var, runtime_var_name)`.
    """
    m_env = _ENV_TOKEN_RE.match(raw_value.strip())
    if m_env:
        var_name = m_env.group(1)
        live_val = env_values.get(var_name)
        if live_val is None:
            live_val = os.environ.get(var_name, "")
        return live_val, f"${{ENV:{var_name}}}", var_name, None

    if _UNIQUE_SLUG_TOKEN in raw_value:
        prefix = _derive_slug_prefix(raw_value)
        observed = raw_value.replace(_UNIQUE_SLUG_TOKEN, run_slug)
        var_key = "uniqueSlugVal"
        runtime_vars["unique_slug"] = {
            "var_name": var_key,
            "prefix": prefix,
            "template": raw_value,
            "observed_value": observed,
            "run_slug": run_slug,
        }
        return observed, raw_value, None, var_key

    # Auto-bind env-backed login credentials (TEST_EMAIL / TEST_USERNAME / TEST_PASSWORD) if LLM emitted the literal
    raw_stripped = raw_value.strip()
    if raw_stripped:
        for env_key in ("TEST_PASSWORD", "TEST_INVALID_PASSWORD", "TEST_EMAIL", "TEST_USERNAME"):
            env_val = env_values.get(env_key)
            if env_val is None:
                env_val = os.environ.get(env_key)
            if env_val and raw_stripped == env_val.strip():
                return env_val, f"${{ENV:{env_key}}}", env_key, None

    return raw_value, raw_value, None, None


def _signal_matches_text(text: str, signal: str) -> bool:
    sig = (signal or "").strip()
    if not text or not sig:
        return False
    # Short/numeric signals (e.g. "1", "2") must match as standalone tokens, never inside "$14.15".
    if re.fullmatch(r"\d+(?:\.\d+)?", sig) or len(sig) <= 2:
        return bool(re.search(rf"(?<![a-z0-9.$]){re.escape(sig)}(?![a-z0-9.])", text, re.I))
    return sig.lower() in text.lower()


def _is_concrete_value_signal(sig: str) -> bool:
    """Return True when a signal represents a concrete value/code rather than a generic English hint."""
    s = (sig or "").strip()
    if not s:
        return False
    if _ENV_TOKEN_RE.match(s) or _UNIQUE_SLUG_TOKEN in s:
        return True
    if any(ch.isdigit() for ch in s):
        return True
    if "_" in s or " " in s:
        return True
    if any(ch.isupper() for ch in s):
        return True
    if len(s) <= 4:
        return True
    return False


def _strip_aria_line_text(raw_line: str) -> str:
    """Extract human-visible text content from one Playwright `aria_snapshot()` YAML line."""
    s = raw_line.strip()
    if s.startswith("- "):
        s = s[2:].strip()
    if s.startswith("/url:"):
        return ""
    if s.startswith("text:"):
        return s[5:].strip().strip('"').strip("'")
    m_role_txt = re.match(r"^[a-z0-9_-]+(?:\s+\"([^\"]+)\")?(?:\s+\[[^\]]+\])*:\s*(.+)$", s, re.IGNORECASE)
    if m_role_txt:
        return " ".join(p for p in (m_role_txt.group(1), m_role_txt.group(2)) if p).strip().strip('"')
    m_quoted = re.match(r"^[a-z0-9_-]+\s+\"([^\"]+)\"", s, re.IGNORECASE)
    if m_quoted:
        return m_quoted.group(1).strip()
    return ""


def _aria_container_has_joined_text(aria_snapshot: str, target_text: str) -> bool:
    """Return True if `target_text` appears within a single parent/container subtree of `aria_snapshot`.

    Handles inline-split HTML (e.g. `<span><strong>1</strong> item left</span>`) without collapsing
    unrelated sections of the page.
    """
    needle = re.sub(r"\s+", " ", (target_text or "").strip().lower())
    if not needle or not aria_snapshot:
        return False
    lines = aria_snapshot.splitlines()
    # Check each parent line + its direct/nested children up to 6 adjacent lines in the same container indent
    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        base_indent = len(line) - len(line.lstrip(" "))
        parts: list[str] = []
        head_txt = _strip_aria_line_text(line)
        if head_txt:
            parts.append(head_txt)
        for nxt in lines[idx + 1 : idx + 8]:
            if not nxt.strip():
                continue
            nxt_indent = len(nxt) - len(nxt.lstrip(" "))
            if nxt_indent < base_indent:
                break
            if nxt_indent == base_indent and not head_txt:
                break
            nt = _strip_aria_line_text(nxt)
            if nt:
                parts.append(nt)
            joined = re.sub(r"\s+", " ", " ".join(parts)).strip().lower()
            if needle in joined:
                return True
        if parts:
            joined = re.sub(r"\s+", " ", " ".join(parts)).strip().lower()
            if needle in joined:
                return True
    return False


async def _try_resolve_live_text_signal(
    page: Any,
    signal_text: str,
    *,
    allow_delta_disambiguation: bool = False,
    preferred_role: str = "",
) -> tuple[str, str] | None:
    """Verify a concrete text signal directly in the live DOM via `get_by_text` (or delta-scoped container disambiguation)."""
    clean = (signal_text or "").strip()
    if not clean:
        return None
    for exact_flag, prefix in ((True, "text"), (False, "text_substr")):
        try:
            loc = page.get_by_text(clean, exact=exact_flag)
            cnt = await loc.count()
            if cnt == 1 and await loc.first.is_visible():
                return f'{prefix}="{clean}"', clean
        except Exception:
            continue
    if allow_delta_disambiguation:
        # Prefer role/container-scoped unambiguous locators first (listitem, tab, heading, main region)
        role_order = [r for r in (preferred_role, "listitem", "tab", "heading", "status") if r and r != "text"]
        for r_name in dict.fromkeys(role_order):
            try:
                rloc = page.get_by_role(r_name).filter(has_text=clean)
                rcnt = await rloc.count()
                if rcnt == 1 and await rloc.first.is_visible():
                    return f'role={r_name}[filter="{clean}"]', clean
                if rcnt > 1 and await rloc.first.is_visible():
                    return f'role={r_name}[filter="{clean}"]>>nth=0', clean
            except Exception:
                continue
        try:
            mloc = page.get_by_role("main").get_by_text(clean, exact=True)
            mcnt = await mloc.count()
            if mcnt == 1 and await mloc.first.is_visible():
                return f'zone=main>>text="{clean}"', clean
            if mcnt > 1 and await mloc.first.is_visible():
                return f'zone=main>>text="{clean}">>nth=0', clean
        except Exception:
            pass
        try:
            loc = page.get_by_text(clean, exact=True)
            if await loc.count() > 1 and await loc.first.is_visible():
                return f'text="{clean}">>nth=0', clean
        except Exception:
            pass
    return None


def _expand_signal_value(
    sig: str,
    runtime_vars: dict[str, dict[str, Any]],
    env_values: dict[str, str] | None = None,
) -> str:
    expanded = (sig or "").strip()
    m_env = _ENV_TOKEN_RE.match(expanded)
    if m_env:
        var_name = m_env.group(1)
        env_val = (env_values or {}).get(var_name)
        if env_val is None:
            env_val = os.environ.get(var_name, "")
        expanded = env_val
    if _UNIQUE_SLUG_TOKEN in expanded and "unique_slug" in runtime_vars:
        expanded = expanded.replace(_UNIQUE_SLUG_TOKEN, str(runtime_vars["unique_slug"]["run_slug"]))
    return expanded.strip()


def _match_signal_score(
    text: str,
    signals: list[str],
    runtime_vars: dict[str, dict[str, Any]],
    env_values: dict[str, str] | None = None,
) -> int:
    if not text:
        return 0
    low = text.lower()
    score = 0
    for sig in signals:
        expanded = sig
        m_env = _ENV_TOKEN_RE.match(expanded.strip())
        if m_env:
            var_name = m_env.group(1)
            env_val = (env_values or {}).get(var_name)
            if env_val is None:
                env_val = os.environ.get(var_name, "")
            expanded = env_val
            if not expanded:
                continue
        if _UNIQUE_SLUG_TOKEN in expanded and "unique_slug" in runtime_vars:
            expanded = expanded.replace(_UNIQUE_SLUG_TOKEN, str(runtime_vars["unique_slug"]["run_slug"]))
        if _signal_matches_text(text, expanded):
            score += 3
            if text.strip().lower() == expanded.strip().lower():
                score += 2
        else:
            tokens = [t for t in re.split(r"[^a-z0-9]+", expanded.lower()) if len(t) >= 4]
            if tokens and any(t in low for t in tokens):
                score += 2
    if "unique_slug" in runtime_vars:
        obs = str(runtime_vars["unique_slug"].get("observed_value") or "").lower()
        prefix = str(runtime_vars["unique_slug"].get("prefix") or "").lower()
        sig_blob = " ".join(signals).lower()
        wants_entity = (
            not signals
            or _UNIQUE_SLUG_TOKEN in sig_blob
            or (prefix and prefix in sig_blob)
        )
        if wants_entity and obs and obs in low:
            score += 4
    return score


async def _bind_postcondition_evidence(
    page: Any,
    pc: Postcondition,
    snapshot: XRaySnapshot,
    evidence_node_ids: list[str],
    subgoal_responses: list[NetworkResponseEvent],
    runtime_vars: dict[str, dict[str, Any]],
    *,
    subgoal_start_url: str = "",
    subgoal_kind: str = "act",
    steps_recorded: int = 0,
    initial_requested_url: str = "",
    subgoal_added_keys: set[str] | None = None,
    claimed_node_ids: set[str] | None = None,
    env_values: dict[str, str] | None = None,
    filled_keys_in_subgoal: set[str] | None = None,
    prior_entity_names: list[str] | None = None,
    subgoal_dialogs: list[DialogEvent] | None = None,
) -> dict[str, Any] | None:
    """Verify and bind live DOM/URL/network evidence for a single Postcondition."""
    by_id: dict[str, XRayElement] = {el.node_id: el for el in snapshot.elements}

    if pc.kind == "dialog_handled" and subgoal_dialogs:
        last_dlg = subgoal_dialogs[-1]
        return {
            "kind": "dialog_handled",
            "dialog_type": last_dlg.dialog_type,
            "dialog_message": last_dlg.message,
            "url": snapshot.url,
        }

    if pc.kind == "url_matches":
        url_path = urlsplit(snapshot.url).path or "/"
        explicit_path_signals = [
            s.strip()
            for s in (pc.expected_signals or [])
            if isinstance(s, str) and s.strip().startswith(("/", "http://", "https://"))
        ]
        slug_token_signals = [
            s.strip()
            for s in (pc.expected_signals or [])
            if isinstance(s, str) and s.strip() and not s.strip().startswith(("/", "http://", "https://"))
        ]
        if explicit_path_signals:
            ok = False
            for exp in explicit_path_signals:
                if _UNIQUE_SLUG_TOKEN in exp and "unique_slug" in runtime_vars:
                    exp = exp.replace(_UNIQUE_SLUG_TOKEN, str(runtime_vars["unique_slug"]["run_slug"]))
                if exp == "/" and url_path == "/":
                    ok = True
                    break
                if exp != "/" and exp.lower() in snapshot.url.lower():
                    ok = True
                    break
            if not ok:
                return None
        elif slug_token_signals:
            # If the URL genuinely changed inside this subgoal (e.g. /login -> /), allow binding immediately.
            # If the URL did NOT change (prior subgoal already landed directly on the destination URL),
            # allow binding ONLY when `page.url` matches the expected slug tokens and is not the landing root `/`.
            url_changed_in_sg = False
            if subgoal_start_url:
                sp_s = urlsplit(subgoal_start_url)
                cp_s = urlsplit(snapshot.url)
                url_changed_in_sg = (cp_s.path, cp_s.query, cp_s.fragment) != (sp_s.path, sp_s.query, sp_s.fragment)
            if not url_changed_in_sg:
                if subgoal_kind == "auth" or url_path == "/":
                    return None
                norm_url = re.sub(r"[^a-z0-9]+", " ", snapshot.url.lower())
                matched_toks = [
                    tok
                    for tok in slug_token_signals
                    if re.sub(r"[^a-z0-9]+", " ", _expand_signal_value(tok, runtime_vars, env_values=env_values).lower()).strip() in norm_url
                ]
                if not matched_toks:
                    return None
        elif subgoal_kind == "navigate" and steps_recorded == 0:
            # Initial-load navigate subgoal: already navigated to start_url (possibly auto-redirected).
            if not snapshot.url or (snapshot.url == initial_requested_url and len(snapshot.elements) == 0):
                return None
        elif subgoal_start_url:
            start_parts = urlsplit(subgoal_start_url)
            cur_parts = urlsplit(snapshot.url)
            if (cur_parts.path, cur_parts.query, cur_parts.fragment) == (
                start_parts.path,
                start_parts.query,
                start_parts.fragment,
            ):
                # Keep strict route-change enforcement for auth sub-goals (failed logins stay on /login).
                if subgoal_kind == "auth":
                    return None
                # Same-URL SPA drawer/modal/popover fallback: if opening a view revealed >= 2 new elements
                # including an interactive control or heading/dialog, bind the revealed DOM view instead.
                added_keys = subgoal_added_keys or set()
                added_els = [el for el in snapshot.elements if el.stable_key in added_keys]
                prominent_roles = ("dialog", "alertdialog", "heading", "button", "link", "textbox", "combobox")
                prominent_added = [el for el in added_els if el.role in prominent_roles and (el.name or "").strip()]
                if len(added_els) >= 2 and prominent_added:
                    cited_set = set(evidence_node_ids)
                    prominent_added.sort(
                        key=lambda e: (
                            0 if e.node_id in cited_set else 1,
                            0 if e.role in ("dialog", "alertdialog", "heading") else (1 if e.role == "button" else 2),
                        )
                    )
                    for chosen_el in prominent_added:
                        try:
                            _, loc_spec = await resolve_xray_locator(page, chosen_el)
                            return {
                                "kind": "element_state",
                                "node_id": chosen_el.node_id,
                                "locator_spec": loc_spec,
                                "role": chosen_el.role,
                                "name": chosen_el.name,
                                "zone": chosen_el.zone,
                                "name_source": chosen_el.name_source,
                                "observed_text": chosen_el.name,
                                "states": dict(chosen_el.states),
                                "url": snapshot.url,
                                "in_page_drawer_fallback": True,
                            }
                        except Exception:
                            continue
                return None
        return {
            "kind": "url_matches",
            "url": snapshot.url,
            "url_path": url_path,
            "expected_signals": list(pc.expected_signals),
        }

    if pc.kind == "network_status":
        matched_resp: NetworkResponseEvent | None = None
        for r in reversed(subgoal_responses):
            if not pc.expected_signals:
                if r.ok:
                    matched_resp = r
                    break
            else:
                sig_blob = f"{r.method} {r.path} {r.status}".lower()
                if all(s.lower() in sig_blob for s in pc.expected_signals):
                    matched_resp = r
                    break
        if matched_resp is None:
            return None
        ev: dict[str, Any] = {
            "kind": "network_status",
            "method": matched_resp.method,
            "path": matched_resp.path,
            "status": matched_resp.status,
            "url": snapshot.url,
            "url_path": urlsplit(snapshot.url).path or "/",
        }
        # Also attach a live DOM node if cited so compiled specs can assert visible state too.
        for nid in evidence_node_ids:
            el = by_id.get(nid)
            if el is not None:
                try:
                    _, loc_spec = await resolve_xray_locator(page, el)
                    ev["locator_spec"] = loc_spec
                    ev["role"] = el.role
                    ev["name"] = el.name
                    ev["observed_text"] = el.name
                    ev["zone"] = el.zone
                    if "unique_slug" in runtime_vars:
                        obs_slug_val = str(runtime_vars["unique_slug"].get("observed_value") or "")
                        if obs_slug_val and obs_slug_val.lower() in el.name.lower():
                            ev["uses_runtime_var"] = True
                            ev["runtime_var_name"] = str(runtime_vars["unique_slug"]["var_name"])
                    break
                except Exception:
                    continue
        return ev

    # DOM-backed postconditions: text_visible, error_displayed, entity_persisted, element_state, dialog_handled
    cited_ids = set(evidence_node_ids)
    added_keys = subgoal_added_keys or set()
    cited_elements = [by_id[nid] for nid in evidence_node_ids if nid in by_id]
    diff_added_elements = [
        el for el in snapshot.elements if el.stable_key in added_keys and el.node_id not in cited_ids
    ]
    seen_ids = cited_ids | {el.node_id for el in diff_added_elements}
    candidate_pool = cited_elements + diff_added_elements + [el for el in snapshot.elements if el.node_id not in seen_ids]

    best_el: XRayElement | None = None
    best_score = -1
    best_is_value_match = False
    claimed = claimed_node_ids or set()
    filled_in_sg = filled_keys_in_subgoal or set()
    value_signals = list(pc.expected_signals or [])
    if not value_signals and pc.description:
        # Extract standalone numeric value hints from description if expected_signals is empty
        num_hits = re.findall(r"\b(\d+(?:\.\d+)?)\b", pc.description)
        value_signals.extend(num_hits)

    is_generic_placeholder_pc = bool(pc.expected_signals) and all(
        str(s).strip().lower() in _GENERIC_PLACEHOLDER_SIGNALS for s in (pc.expected_signals or [])
    )
    has_concrete_signal = (not is_generic_placeholder_pc) and any(
        _is_concrete_value_signal(s) for s in (pc.expected_signals or [])
    )
    prior_entities = [p.strip() for p in (prior_entity_names or []) if p and len(p.strip()) >= 4]
    sig_and_desc_lower = f"{' '.join(pc.expected_signals or [])} {pc.description or ''}".lower()

    for idx, el in enumerate(candidate_pool):
        curr_val = str(el.states.get("current_value") or "").strip()
        # Never let a freshly filled input from the SAME SubGoal satisfy a post-submit text_visible/entity_persisted
        # assertion via self-echoed toHaveValue (e.g. search box echoing the query instead of search results).
        allow_val_match = not (
            el.stable_key in filled_in_sg and pc.kind in ("text_visible", "entity_persisted")
        )
        is_value_input = (
            allow_val_match
            and el.role in ("spinbutton", "textbox", "combobox")
            and bool(curr_val)
            and curr_val != "[REDACTED]"
        )
        is_checkable = el.role in ("checkbox", "radio", "switch") and isinstance(el.states.get("checked"), bool)
        is_interactive_state = pc.kind == "element_state" and el.role in _ELEMENT_STATE_INTERACTIVE_ROLES
        if not (el.name or "").strip() and not is_value_input and not is_checkable and not is_interactive_state:
            continue
        is_cited = el.node_id in cited_ids
        is_diff_added = el.stable_key in added_keys
        is_content = el.role in _CONTENT_EVIDENCE_ROLES
        el_name_low = (el.name or "").strip().lower()
        matches_prior_entity = bool(
            el_name_low
            and prior_entities
            and any(pe.lower() in el_name_low or el_name_low in pe.lower() for pe in prior_entities)
        )
        is_cited_generic_entity = (
            is_cited
            and bool(el_name_low)
            and (is_content or el.role in ("link", "row", "listitem"))
            and (is_generic_placeholder_pc or not pc.expected_signals or matches_prior_entity)
        )

        name_sig_score = _match_signal_score(el.name, pc.expected_signals, runtime_vars, env_values=env_values)
        val_sig_score = (
            _match_signal_score(curr_val, value_signals, runtime_vars, env_values=env_values)
            if (is_value_input and pc.kind in ("element_state", "text_visible", "entity_persisted"))
            else 0
        )
        role_syn_score = 0
        if is_interactive_state:
            syns = _ROLE_SYNONYMS.get(el.role, (el.role,))
            if any(re.search(rf"\b{re.escape(syn)}\b", sig_and_desc_lower) for syn in syns):
                role_syn_score = 3
        matched_via_value = is_value_input and val_sig_score > 0 and val_sig_score >= max(name_sig_score, role_syn_score)
        sig_score = val_sig_score if matched_via_value else max(name_sig_score, role_syn_score)
        if sig_score == 0 and matches_prior_entity and (is_generic_placeholder_pc or not pc.expected_signals):
            sig_score = 3

        # Anti-cross-binding: NEVER reuse a node already claimed by another postcondition unless
        # this postcondition's signals explicitly match that node's text/value.
        if el.node_id in claimed and sig_score == 0:
            continue

        # Reject bare non-content action controls (e.g. generic buttons/links) for error/text assertions
        # unless their label/value matches expected_signals OR the agent explicitly cited a generic/prior entity node.
        if (
            pc.kind in ("error_displayed", "text_visible")
            and not is_content
            and sig_score == 0
            and not is_cited_generic_entity
        ):
            continue

        score = sig_score
        if matched_via_value:
            score += 3
        elif pc.kind == "error_displayed" and el.role in ("alert", "status"):
            score += 4
        elif is_content:
            score += 2
        elif is_cited_generic_entity:
            score += 2
        elif is_interactive_state:
            score += 2
        if is_cited:
            score += 1
        if is_diff_added:
            score += 4
            if el.zone == "main" and (is_content or el.role in ("listitem", "tab", "heading")):
                score += 2

        if pc.expected_signals and sig_score == 0:
            # Concrete value/code signals (numbers, codes, proper nouns, quoted phrases, env tokens)
            # must genuinely match — never fall back to an unrelated visible text node.
            if has_concrete_signal and pc.kind in ("text_visible", "entity_persisted", "element_state"):
                continue
            # Allow semantic content, cited generic entity, or cited interactive-control fallback for abstract hints.
            if not (
                (is_content and (is_cited or is_diff_added or (pc.kind == "error_displayed" and el.role == "alert")))
                or is_cited_generic_entity
                or (is_interactive_state and (is_cited or is_diff_added))
            ):
                continue

        if score > best_score:
            best_score = score
            best_el = el
            best_is_value_match = matched_via_value

    if best_el is None and pc.kind in ("text_visible", "entity_persisted", "error_displayed") and pc.expected_signals:
        # Fix 1b & Fix 2: Inline-split HTML text matching AND post-action DOM-delta multi-node disambiguation.
        cur_p_t = urlsplit(snapshot.url)
        st_p_t = urlsplit(subgoal_start_url) if subgoal_start_url else cur_p_t
        has_live_delta = bool(steps_recorded >= 1 and (
            len(added_keys) > 0
            or (bool(subgoal_start_url) and (cur_p_t.path, cur_p_t.query, cur_p_t.fragment) != (st_p_t.path, st_p_t.query, st_p_t.fragment))
        ))
        for raw_sig in pc.expected_signals:
            exp_sig = _expand_signal_value(str(raw_sig), runtime_vars, env_values=env_values)
            if not exp_sig:
                continue
            if _aria_container_has_joined_text(snapshot.aria_snapshot or "", exp_sig):
                resolved_txt = await _try_resolve_live_text_signal(
                    page, exp_sig, allow_delta_disambiguation=has_live_delta
                )
                if resolved_txt is not None:
                    loc_spec, matched_txt = resolved_txt
                    return {
                        "kind": pc.kind,
                        "node_id": None,
                        "locator_spec": loc_spec,
                        "role": "text",
                        "name": matched_txt,
                        "zone": "main",
                        "name_source": "text",
                        "observed_text": matched_txt,
                        "states": {},
                        "url": snapshot.url,
                        "uses_runtime_var": False,
                        "runtime_var_name": None,
                    }

    if best_el is None and pc.kind == "element_state" and steps_recorded >= 1:
        # Fix 2b: When an action already produced verifiable live state progression (URL changed OR 2xx API
        # response + DOM additions) and expected_signals was abstract prose, bind newly observed live DOM/URL evidence.
        cur_p = urlsplit(snapshot.url)
        st_p = urlsplit(subgoal_start_url) if subgoal_start_url else cur_p
        url_progressed = bool(subgoal_start_url) and (cur_p.path, cur_p.query, cur_p.fragment) != (
            st_p.path,
            st_p.query,
            st_p.fragment,
        )
        api_ok = any(r.ok for r in subgoal_responses)
        if url_progressed or (api_ok and len(added_keys) > 0):
            prog_candidates = [
                el
                for el in (cited_elements + diff_added_elements)
                if (el.name or "").strip() and el.node_id not in claimed
            ]
            prog_candidates.sort(
                key=lambda e: (
                    0 if e.role in ("heading", "alert", "status", "dialog", "alertdialog") else (1 if e.role in ("text", "link", "listitem") else 2),
                    0 if e.node_id in cited_ids else 1,
                )
            )
            for chosen in prog_candidates:
                try:
                    _, loc_spec = await resolve_xray_locator(page, chosen)
                    return {
                        "kind": pc.kind,
                        "node_id": chosen.node_id,
                        "locator_spec": loc_spec,
                        "role": chosen.role,
                        "name": chosen.name,
                        "zone": chosen.zone,
                        "name_source": chosen.name_source,
                        "observed_text": chosen.name,
                        "states": dict(chosen.states),
                        "url": snapshot.url,
                        "uses_runtime_var": False,
                        "runtime_var_name": None,
                    }
                except Exception:
                    continue
            if url_progressed:
                return {
                    "kind": "url_matches",
                    "url": snapshot.url,
                    "url_path": urlsplit(snapshot.url).path or "/",
                    "expected_signals": [],
                }

    if best_el is None:
        return None

    # Fail closed if text_visible only matched a pre-existing static nav/header/footer link with zero action/delta
    if (
        pc.kind == "text_visible"
        and steps_recorded == 0
        and len(added_keys) == 0
        and best_el.role == "link"
        and best_el.zone in ("nav", "header", "footer", "sidebar")
    ):
        return None

    loc_spec: str | None = None
    override_obs_text: str | None = None
    try:
        _, loc_spec = await resolve_xray_locator(page, best_el)
    except Exception:
        # Fix 1a & Fix 2: Joined ARIA `[text]` fallback + post-action DOM-delta multi-node disambiguation.
        cur_p_b = urlsplit(snapshot.url)
        st_p_b = urlsplit(subgoal_start_url) if subgoal_start_url else cur_p_b
        has_delta_b = bool(
            best_el.stable_key in added_keys
            or (
                steps_recorded >= 1
                and (
                    len(added_keys) > 0
                    or (bool(subgoal_start_url) and (cur_p_b.path, cur_p_b.query, cur_p_b.fragment) != (st_p_b.path, st_p_b.query, st_p_b.fragment))
                )
            )
        )
        if pc.kind in ("text_visible", "entity_persisted", "error_displayed") and pc.expected_signals:
            for raw_sig in pc.expected_signals:
                exp_sig = _expand_signal_value(str(raw_sig), runtime_vars, env_values=env_values)
                if exp_sig and (
                    _signal_matches_text(best_el.name or "", exp_sig)
                    or _aria_container_has_joined_text(snapshot.aria_snapshot or "", exp_sig)
                ):
                    resolved_txt = await _try_resolve_live_text_signal(
                        page,
                        exp_sig,
                        allow_delta_disambiguation=has_delta_b,
                        preferred_role=best_el.role,
                    )
                    if resolved_txt is not None:
                        loc_spec, override_obs_text = resolved_txt
                        break
        if loc_spec is None and pc.kind == "element_state" and not pc.expected_signals and steps_recorded >= 1:
            # Iterate remaining valid post-action delta candidate nodes when first best_el fails locator resolution
            cur_p_e = urlsplit(snapshot.url)
            st_p_e = urlsplit(subgoal_start_url) if subgoal_start_url else cur_p_e
            url_prog_e = bool(subgoal_start_url) and (cur_p_e.path, cur_p_e.query, cur_p_e.fragment) != (
                st_p_e.path,
                st_p_e.query,
                st_p_e.fragment,
            )
            if url_prog_e or len(added_keys) > 0:
                alt_pool = [
                    el
                    for el in (cited_elements + diff_added_elements)
                    if el.node_id != best_el.node_id and (el.name or "").strip() and el.node_id not in claimed
                ]
                alt_pool.sort(
                    key=lambda e: (
                        0 if e.role in ("heading", "alert", "status", "dialog", "alertdialog") else (1 if e.role in ("button", "link", "listitem", "text") else 2),
                        0 if e.node_id in cited_ids else 1,
                    )
                )
                for alt_el in alt_pool:
                    try:
                        _, alt_loc = await resolve_xray_locator(page, alt_el)
                        best_el = alt_el
                        loc_spec = alt_loc
                        break
                    except Exception:
                        continue
        if loc_spec is None:
            return None

    obs_str = (
        override_obs_text
        if override_obs_text is not None
        else (str(best_el.states.get("current_value") or "").strip() if best_is_value_match else best_el.name)
    )
    matched_rv_name: str | None = None
    if "unique_slug" in runtime_vars:
        obs_slug_val = str(runtime_vars["unique_slug"].get("observed_value") or "")
        if obs_slug_val and obs_slug_val.lower() in obs_str.lower():
            matched_rv_name = str(runtime_vars["unique_slug"]["var_name"])

    matched_env_var: str | None = None
    if obs_str and env_values:
        for ek, ev_val in env_values.items():
            if ev_val and len(ev_val) >= 4 and (ev_val == obs_str or ev_val in obs_str):
                matched_env_var = ek
                break

    safe_obs_str = f"${{ENV:{matched_env_var}}}" if matched_env_var else obs_str
    ev_out: dict[str, Any] = {
        "kind": pc.kind,
        "node_id": best_el.node_id,
        "locator_spec": loc_spec,
        "role": best_el.role,
        "name": f"${{ENV:{matched_env_var}}}" if matched_env_var else best_el.name,
        "zone": best_el.zone,
        "name_source": best_el.name_source,
        "observed_text": safe_obs_str,
        "states": dict(best_el.states),
        "url": snapshot.url,
        "test_id": best_el.test_id,
        "test_id_attr": best_el.test_id_attr,
        "css_fallback": best_el.css_fallback,
        "uses_runtime_var": bool(matched_rv_name),
        "runtime_var_name": matched_rv_name,
    }
    if matched_env_var:
        ev_out["env_var"] = matched_env_var
    if best_is_value_match:
        ev_out["assertion_kind"] = "value"
        ev_out["observed_value"] = safe_obs_str
    return ev_out


async def _invoke_decider(decider: TAODecider, ctx: TAODeciderContext) -> TAOAction:
    out = decider(ctx)
    if inspect.isawaitable(out):
        return await out
    return out


def _collect_secret_literals(env_values: dict[str, str]) -> list[str]:
    secrets: set[str] = set()
    for src in (env_values, os.environ):
        for k, v in src.items():
            ku = str(k).upper()
            if any(tok in ku for tok in ("PASSWORD", "PASSWD", "SECRET", "TOKEN", "API_KEY")):
                sv = str(v or "")
                if len(sv) >= 4:
                    secrets.add(sv)
    return sorted(secrets, key=len, reverse=True)


def _redact_text(text: str | None, secret_literals: list[str]) -> str | None:
    if text is None:
        return None
    out = str(text)
    for sec in secret_literals:
        if sec in out:
            out = out.replace(sec, "[REDACTED]")
    return out


def _summarize_visible_elements(snapshot: XRaySnapshot, secret_literals: list[str], limit: int = 20) -> list[str]:
    sample: list[str] = []
    for el in snapshot.elements[:limit]:
        st_parts = []
        for k, v in el.states.items():
            display_k = "value" if k == "current_value" else k
            if k == "current_value" and isinstance(v, str):
                rv = _redact_text(v, secret_literals) or ""
                st_parts.append(f'{display_k}="{rv}"')
            elif isinstance(v, bool):
                st_parts.append(f"{display_k}={str(v).lower()}")
            elif isinstance(v, list):
                rendered = ", ".join(json.dumps(str(item), ensure_ascii=False) for item in v)
                st_parts.append(f"{display_k}=[{rendered}]")
            else:
                st_parts.append(f'{display_k}="{v}"')
        if el.offscreen:
            st_parts.append(f'offscreen="{el.offscreen}"')
        st_str = (" {" + ", ".join(st_parts) + "}") if st_parts else ""
        sample.append(f'{el.node_id} [{el.role}] "{el.name}"{st_str}')
    return sample


def _sanitize_raw_action(
    decision: TAOAction | None,
    *,
    elem: XRayElement | None,
    secret_literals: list[str],
) -> dict[str, Any]:
    if decision is None:
        return {}
    val = decision.value
    if val is not None:
        if _ENV_TOKEN_RE.match(val.strip()):
            safe_val: str | None = val.strip()
        elif elem is not None and (
            "password" in (elem.name or "").lower()
            or "password" in (elem.locator_hint or "").lower()
            or elem.states.get("current_value") == "[REDACTED]"
        ):
            safe_val = "[REDACTED]"
        else:
            safe_val = _redact_text(val, secret_literals)
    else:
        safe_val = None
    return {
        "action": decision.action,
        "node_id": decision.node_id,
        "value": safe_val,
        "key": decision.key,
        "direction": decision.direction,
        "url": decision.url,
        "evidence_node_ids": list(decision.evidence_node_ids),
        "reasoning": _redact_text(decision.reasoning, secret_literals) or "",
        "reason": _redact_text(decision.reason, secret_literals) or "",
    }


def _summarize_diff(diff: XRayDiff | None) -> dict[str, Any]:
    if diff is None:
        return {}
    return {
        "has_meaningful_delta": diff.has_meaningful_delta,
        "url_changed": list(diff.url_changed) if diff.url_changed else None,
        "added_count": len(diff.added),
        "removed_count": len(diff.removed),
        "changed_count": len(diff.changed),
    }


def _summarize_telemetry(tel: StepTelemetry | None) -> dict[str, Any]:
    if tel is None:
        return {}
    return {
        "responses": [f"{r.method} {r.path} -> {r.status}" for r in tel.responses],
        "dialogs": [f'{d.dialog_type}("{d.message}")' for d in tel.dialogs],
        "console_errors": list(tel.console_errors),
        "failed_requests": [f"{f.method} {f.path} -> {f.error_text}" for f in tel.failed_requests],
    }


def _build_subgoal_outcome(
    sg: SubGoal,
    *,
    turns_used: int,
    steps_recorded: int,
    failure_reason: str | None,
) -> dict[str, Any]:
    return {
        "id": sg.id,
        "kind": sg.kind,
        "intent": sg.intent,
        "max_actions": sg.max_actions,
        "status": sg.status,
        "turns_used": turns_used,
        "steps_recorded": steps_recorded,
        "postconditions": [
            {
                "id": pc.id,
                "kind": pc.kind,
                "expected_signals": list(pc.expected_signals),
                "bound": bool(pc.verified_evidence),
            }
            for pc in sg.postconditions
        ],
        "failure_reason": failure_reason,
    }


class TAORunner:
    """Executes a `TestContract` one `SubGoal` at a time via XRayObserver + PageTelemetryTracker."""

    def __init__(
        self,
        *,
        decider: TAODecider | None = None,
        vision_decider: Callable[[str, str], str] | None = None,
        max_vision_fallbacks_per_subgoal: int = 1,
        env_values: dict[str, str] | None = None,
        quiet_ms: int = 200,
        settle_timeout_ms: int = 4000,
        max_elements_for_llm: int = 80,
        audit_recorder: Any | None = None,
    ) -> None:
        self._decider: TAODecider = decider or LLMTAODecider()
        self._vision_decider = vision_decider
        self._max_vision_fallbacks_per_subgoal = max(0, int(max_vision_fallbacks_per_subgoal))
        self._env_values: dict[str, str] = dict(env_values) if env_values is not None else {}
        self._quiet_ms = quiet_ms
        self._settle_timeout_ms = settle_timeout_ms
        self._max_elements_for_llm = max_elements_for_llm
        self._audit = audit_recorder
        self.last_turn_records: list[TAOTurnRecord] = []
        self.last_subgoal_outcomes: list[dict[str, Any]] = []
        self.last_subgoal_aria_snapshots: dict[str, str] = {}
        self.last_vision_fallbacks_used: int = 0
        self.last_app_bug_signals: list[dict[str, Any]] = []
        self.last_ignored_third_party_pageerrors: list[dict[str, Any]] = []
        self.last_failed_pc: dict[str, Any] | None = None

    def _emit_audit(
        self,
        stage: str,
        owner_code: str,
        status: str,
        *,
        subgoal_id: str | None = None,
        turn: int | None = None,
        duration_ms: int | None = None,
        detail: str = "",
    ) -> None:
        if self._audit is not None:
            try:
                self._audit.emit(
                    stage,
                    owner_code,
                    status,
                    subgoal_id=subgoal_id,
                    turn=turn,
                    duration_ms=duration_ms,
                    detail=detail,
                )
            except Exception:
                pass

    async def run(self, page: Any, contract: TestContract) -> TAOExecutionTrace:
        """Run all SubGoals in order, binding live postcondition evidence and failing closed on stall/error."""
        working = TestContract.from_dict(contract.to_yaml_dict(), validate=True)
        expects_error_state = _contract_expects_error_state(working)
        tracker = PageTelemetryTracker(page, target_url=working.start_url)
        run_slug = f"{int(time.time() * 1000):x}"[-6:] + uuid.uuid4().hex[:4]
        runtime_vars: dict[str, dict[str, Any]] = {}
        executed_steps: list[ExecutedTAOStep] = []
        subgoal_statuses: dict[str, str] = {}
        completed_summary: list[str] = []
        recoverable_errors: list[str] = []
        turn_records: list[TAOTurnRecord] = []
        subgoal_outcomes: list[dict[str, Any]] = []
        subgoal_aria_snapshots: dict[str, str] = {}
        app_bug_signals: list[dict[str, Any]] = []
        ignored_third_party_pageerrors: list[dict[str, Any]] = []
        last_failed_pc: dict[str, Any] | None = None
        prior_entity_names: list[str] = []
        total_vision_fallbacks = 0
        self.last_turn_records = turn_records
        self.last_subgoal_outcomes = subgoal_outcomes
        self.last_subgoal_aria_snapshots = subgoal_aria_snapshots
        self.last_vision_fallbacks_used = 0
        self.last_app_bug_signals = app_bug_signals
        self.last_ignored_third_party_pageerrors = ignored_third_party_pageerrors
        self.last_failed_pc = None
        secret_literals = _collect_secret_literals(self._env_values)
        loop_breaker_triggered = False
        global_step_idx = 0

        def _parse_action_json(raw_txt: str) -> TAOAction:
            t = (raw_txt or "").strip()
            if t.startswith("```"):
                parts = t.split("```")
                if len(parts) >= 2:
                    t = parts[1].strip()
                    if t.lower().startswith("json"):
                        t = t[4:].strip()
            s_i = t.find("{")
            e_i = t.rfind("}")
            if s_i >= 0 and e_i > s_i:
                t = t[s_i : e_i + 1]
            parsed = json.loads(t)
            if isinstance(parsed, dict) and parsed.get("action") == "press_key":
                parsed["action"] = "press"
            return TAOAction.model_validate(parsed)

        def _append_turn(
            *,
            sg_obj: SubGoal,
            t_idx: int,
            snap_before: XRaySnapshot,
            decision_obj: TAOAction | None,
            elem_obj: XRayElement | None,
            resolved_loc: str | None,
            outcome: TAOTurnOutcome,
            err_detail: str | None = None,
            url_after: str | None = None,
            diff_obj: XRayDiff | None = None,
            tel_obj: StepTelemetry | None = None,
            vision_used: bool = False,
            vis_trigger: Literal["loop_broken", "repeated_error", "zero_delta", "budget_warning", "subgoal_blocked"] | None = None,
        ) -> None:
            turn_records.append(
                TAOTurnRecord(
                    subgoal_id=sg_obj.id,
                    turn_index=t_idx,
                    max_actions=sg_obj.max_actions,
                    url_before=snap_before.url,
                    title_before=snap_before.title,
                    visible_count=len(snap_before.elements),
                    excluded_hidden_count=snap_before.excluded_hidden_count,
                    excluded_occluded_count=snap_before.excluded_occluded_count,
                    visible_sample=_summarize_visible_elements(snap_before, secret_literals),
                    raw_action=_sanitize_raw_action(
                        decision_obj, elem=elem_obj, secret_literals=secret_literals
                    ),
                    resolved_locator=resolved_loc,
                    outcome=outcome,
                    error_detail=_redact_text(err_detail, secret_literals),
                    url_after=url_after,
                    diff_summary=_summarize_diff(diff_obj),
                    telemetry_summary=_summarize_telemetry(tel_obj),
                    vision_fallback_used=vision_used,
                    vision_trigger=vis_trigger,
                )
            )

        try:
            init_t0 = time.monotonic()
            self._emit_audit("INIT_LISTENER", "tao_runner.py::TAORunner.run", "start", subgoal_id="INIT", detail=f"goto {working.start_url}")
            await page.goto(working.start_url, wait_until="domcontentloaded")
            await tracker.wait_for_settle(page, quiet_ms=self._quiet_ms, timeout_ms=self._settle_timeout_ms)
            init_tel = tracker.drain_step_telemetry()
            init_bug_sigs, init_ignored_pe = _extract_step_app_bug_signals(
                init_tel, subgoal_id="INIT", page_url=page.url, phase="INIT"
            )
            if init_ignored_pe:
                ignored_third_party_pageerrors.extend(init_ignored_pe)
                self._emit_audit(
                    "INIT_LISTENER",
                    "tao_runner.py::_extract_step_app_bug_signals",
                    "pass",
                    subgoal_id="INIT",
                    duration_ms=int((time.monotonic() - init_t0) * 1000),
                    detail=f"Ignored {len(init_ignored_pe)} third-party/unknown-origin INIT pageerror(s): {init_ignored_pe[0].get('message', '')[:120]}",
                )
            if init_bug_sigs and not expects_error_state:
                app_bug_signals.extend(init_bug_sigs)
                bug_reason = _format_app_bug_reason(init_bug_sigs)
                self._emit_audit(
                    "INIT_LISTENER",
                    "tao_runner.py::_extract_step_app_bug_signals",
                    "fail",
                    subgoal_id="INIT",
                    duration_ms=int((time.monotonic() - init_t0) * 1000),
                    detail=bug_reason,
                )
                return TAOExecutionTrace(
                    contract=working,
                    steps=executed_steps,
                    runtime_vars=runtime_vars,
                    subgoal_statuses=subgoal_statuses,
                    all_passed=False,
                    failure_reason=bug_reason,
                    loop_breaker_triggered=False,
                    recoverable_errors=recoverable_errors,
                    turn_records=turn_records,
                    subgoal_outcomes=subgoal_outcomes,
                    subgoal_aria_snapshots=subgoal_aria_snapshots,
                    vision_fallbacks_used=total_vision_fallbacks,
                    app_bug_detected=True,
                    app_bug_reason=bug_reason,
                    app_bug_signals=app_bug_signals,
                    ignored_third_party_pageerrors=ignored_third_party_pageerrors,
                    last_failed_pc=last_failed_pc,
                )
            if not init_ignored_pe:
                self._emit_audit(
                    "INIT_LISTENER",
                    "tao_runner.py::TAORunner.run",
                    "pass",
                    subgoal_id="INIT",
                    duration_ms=int((time.monotonic() - init_t0) * 1000),
                    detail=f"Loaded {page.url}",
                )

            # Fix 3: Generic anti-bot / CAPTCHA fast-fail check at INIT
            try:
                init_aria = str(await page.locator("body").aria_snapshot() or "")
                init_title = str(await page.title() or "")
            except Exception:
                init_aria, init_title = "", ""
            init_bot_hit = _detect_bot_wall_challenge(init_aria, init_title)
            if init_bot_hit:
                bot_reason = f"Bot-wall / CAPTCHA challenge detected at INIT: {init_bot_hit!r}"
                self._emit_audit("INIT_LISTENER", "tao_runner.py::_detect_bot_wall_challenge", "fail", subgoal_id="INIT", detail=bot_reason)
                return TAOExecutionTrace(
                    contract=working,
                    steps=executed_steps,
                    runtime_vars=runtime_vars,
                    subgoal_statuses=subgoal_statuses,
                    all_passed=False,
                    failure_reason=bot_reason,
                    loop_breaker_triggered=False,
                    recoverable_errors=recoverable_errors,
                    turn_records=turn_records,
                    subgoal_outcomes=subgoal_outcomes,
                    subgoal_aria_snapshots=subgoal_aria_snapshots,
                    vision_fallbacks_used=total_vision_fallbacks,
                    ignored_third_party_pageerrors=ignored_third_party_pageerrors,
                    bot_wall_detected=True,
                    bot_wall_reason=bot_reason,
                    bot_wall_phase="INIT",
                    bot_wall_aria_excerpt=init_aria[:1800],
                )

            for sg in working.subgoals:
                sg.status = "in_progress"
                subgoal_statuses[sg.id] = "in_progress"
                subgoal_start_url = page.url
                actions_taken_in_sg: list[str] = []
                subgoal_responses: list[NetworkResponseEvent] = []
                subgoal_dialogs: list[DialogEvent] = []
                subgoal_added_keys: set[str] = set()
                filled_keys_in_sg: set[str] = set()
                zero_delta_counts: dict[tuple[str, str], int] = {}
                blocked_zero_delta_sigs: set[tuple[str, str]] = set()
                recent_step_sigs: list[tuple[str, str, str]] = []
                last_diff: XRayDiff | None = None
                last_telemetry: StepTelemetry | None = None
                recoverable_feedback = ""
                last_vision_recovery = ""
                consecutive_same_done = 0
                last_done_sig: str | None = None
                executed_count = 0
                turn_guard = 0
                eff_max_actions = sg.max_actions
                max_turns = eff_max_actions + 4
                vision_fallbacks_in_sg = 0
                eff_max_vision_fallbacks = self._max_vision_fallbacks_per_subgoal
                vision_bonus_applied = False
                consecutive_zero_delta_turns = 0
                total_errors_or_missing_in_sg = 0
                pending_vision_trigger: Literal["loop_broken", "repeated_error", "zero_delta", "budget_warning", "subgoal_blocked"] | None = None

                while turn_guard < max_turns:
                    turn_guard += 1
                    turn_vision_used = False
                    turn_vision_trigger: Literal["loop_broken", "repeated_error", "zero_delta", "budget_warning", "subgoal_blocked"] | None = None
                    if (
                        pending_vision_trigger is None
                        and vision_fallbacks_in_sg < eff_max_vision_fallbacks
                        and turn_guard >= max(4, eff_max_actions - 2)
                        and executed_count >= max(3, eff_max_actions - 2)
                    ):
                        pending_vision_trigger = "budget_warning"
                    before = await capture_xray_snapshot(page)
                    if before.aria_snapshot:
                        subgoal_aria_snapshots[sg.id] = before.aria_snapshot[:3000]
                    turn_bot_hit = _detect_bot_wall_challenge(before.aria_snapshot or "", before.title or "")
                    if turn_bot_hit:
                        bot_reason = f"Bot-wall / CAPTCHA challenge detected during {sg.id}: {turn_bot_hit!r}"
                        self._emit_audit(
                            "BROWSER_EXPLORER",
                            "tao_runner.py::_detect_bot_wall_challenge",
                            "fail",
                            subgoal_id=sg.id,
                            turn=turn_guard,
                            detail=bot_reason,
                        )
                        sg.status = "failed"
                        subgoal_statuses[sg.id] = "failed"
                        subgoal_outcomes.append(
                            _build_subgoal_outcome(
                                sg,
                                turns_used=turn_guard,
                                steps_recorded=executed_count,
                                failure_reason=bot_reason,
                            )
                        )
                        return TAOExecutionTrace(
                            contract=working,
                            steps=executed_steps,
                            runtime_vars=runtime_vars,
                            subgoal_statuses=subgoal_statuses,
                            all_passed=False,
                            failure_reason=bot_reason,
                            loop_breaker_triggered=False,
                            recoverable_errors=recoverable_errors,
                            turn_records=turn_records,
                            subgoal_outcomes=subgoal_outcomes,
                            subgoal_aria_snapshots=subgoal_aria_snapshots,
                            vision_fallbacks_used=total_vision_fallbacks,
                            ignored_third_party_pageerrors=ignored_third_party_pageerrors,
                            bot_wall_detected=True,
                            bot_wall_reason=bot_reason,
                            bot_wall_phase=sg.id,
                            bot_wall_aria_excerpt=(before.aria_snapshot or "")[:1800],
                        )
                    formatted = format_for_llm(
                        before,
                        last_diff,
                        last_telemetry,
                        max_elements=self._max_elements_for_llm,
                    )
                    ctx = TAODeciderContext(
                        subgoal=sg,
                        snapshot=before,
                        last_diff=last_diff,
                        last_telemetry=last_telemetry,
                        formatted_observation=formatted,
                        completed_subgoals=list(completed_summary),
                        subgoal_actions_taken=list(actions_taken_in_sg),
                        step_in_subgoal=executed_count,
                        remaining_actions=max(0, eff_max_actions - executed_count),
                        recoverable_feedback=recoverable_feedback,
                        last_vision_recovery=last_vision_recovery,
                        blocked_actions=[sig for _, sig in sorted(blocked_zero_delta_sigs)],
                        raw_goal=working.raw_goal,
                    )
                    prev_feedback_for_vision = recoverable_feedback
                    recoverable_feedback = ""
                    last_vision_recovery = ""
                    decision: TAOAction | None = None
                    if (
                        pending_vision_trigger is not None
                        and vision_fallbacks_in_sg < eff_max_vision_fallbacks
                        and (self._vision_decider is not None or isinstance(self._decider, LLMTAODecider))
                    ):
                        fired_trigger = pending_vision_trigger
                        pending_vision_trigger = None
                        try:
                            som_b64 = await capture_som_screenshot_base64(page, before.elements)
                            vis_prompt = (
                                f"You are recovering a STALLED QA browser agent (trigger={fired_trigger}) using this Set-of-Marks numbered screenshot.\n"
                                f"SUBGOAL: {sg.id} ({sg.kind}) — {sg.intent}\n"
                                f"INPUTS: {json.dumps(sg.inputs, ensure_ascii=False)}\n"
                                f"STALL FEEDBACK: {prev_feedback_for_vision}\n"
                                f"ACTIONS TAKEN SO FAR: {json.dumps(actions_taken_in_sg, ensure_ascii=False)}\n"
                                f"NUMBERED ELEMENTS:\n{formatted[:3500]}\n\n"
                                "Inspect the screenshot for overlays (datepickers, modals, cookie banners), obstructed controls, or unlabeled icons.\n"
                                "Return ONLY ONE JSON action object:\n"
                                "- Dismiss overlay: {\"action\":\"press\",\"key\":\"Escape\"} (or \"Tab\" / \"Enter\")\n"
                                "- Act on SoM badge: {\"action\":\"click\",\"node_id\":\"x5\"} or {\"action\":\"fill\",\"node_id\":\"x2\",\"value\":\"...\"} or {\"action\":\"select\",\"node_id\":\"x3\",\"value\":\"...\"}\n"
                                "- Coordinate click (ONLY if an obstructing overlay has no ARIA node): {\"action\":\"click_xy\",\"x\":640,\"y\":200}\n"
                                "- Finish if postconditions are visible: {\"action\":\"subgoal_done\",\"evidence_node_ids\":[\"x1\"],\"reasoning\":\"...\"}."
                            )
                            if self._vision_decider is not None:
                                raw_vis = self._vision_decider(vis_prompt, som_b64)
                            else:
                                from utils.llm_client import call_multimodal_llm

                                vis_model = os.getenv("QA_VISION_MODEL") or "openai/gpt-4o"
                                raw_vis = call_multimodal_llm(vis_prompt, som_b64, model=vis_model)
                            decision = _parse_action_json(raw_vis)
                            turn_vision_used = True
                            turn_vision_trigger = fired_trigger
                            vision_fallbacks_in_sg += 1
                            total_vision_fallbacks += 1
                            self.last_vision_fallbacks_used = total_vision_fallbacks
                            if not vision_bonus_applied:
                                vision_bonus_applied = True
                                eff_max_actions = max(eff_max_actions, max(8, sg.max_actions + 2))
                                max_turns = eff_max_actions + 4
                            vis_act_desc = (
                                f"pressed {decision.key or 'Enter'}"
                                if decision.action == "press"
                                else (
                                    f"clicked coordinates ({decision.x}, {decision.y})"
                                    if decision.action == "click_xy"
                                    else f"{decision.action}({decision.node_id or ''})"
                                )
                            )
                            last_vision_recovery = (
                                f"Vision recovery (trigger={fired_trigger}) executed: {vis_act_desc}. "
                                "Do NOT repeat the previously blocked/zero-delta action; inspect the updated field values and advance to the next remaining step."
                            )
                        except Exception:
                            decision = None

                    if decision is None:
                        try:
                            decision = await _invoke_decider(self._decider, ctx)
                        except (json.JSONDecodeError, ValueError) as json_err:
                            # 1-retry guard for truncated or malformed decider JSON before aborting the subgoal
                            try:
                                decision = await _invoke_decider(self._decider, ctx)
                            except Exception as retry_err:
                                err_msg = f"Decider error on {sg.id} turn {turn_guard} (after 1 retry): {retry_err}"
                                _append_turn(
                                    sg_obj=sg,
                                    t_idx=turn_guard,
                                    snap_before=before,
                                    decision_obj=None,
                                    elem_obj=None,
                                    resolved_loc=None,
                                    outcome="llm_error",
                                    err_detail=err_msg,
                                    url_after=before.url,
                                    vision_used=turn_vision_used,
                                    vis_trigger=turn_vision_trigger,
                                )
                                return TAOExecutionTrace(
                                    contract=working,
                                    steps=executed_steps,
                                    runtime_vars=runtime_vars,
                                    subgoal_statuses={**subgoal_statuses, sg.id: "failed"},
                                    all_passed=False,
                                    failure_reason=err_msg,
                                    loop_breaker_triggered=loop_breaker_triggered,
                                    recoverable_errors=recoverable_errors,
                                    turn_records=turn_records,
                                    subgoal_outcomes=subgoal_outcomes,
                                    subgoal_aria_snapshots=subgoal_aria_snapshots,
                                    vision_fallbacks_used=total_vision_fallbacks,
                                    ignored_third_party_pageerrors=ignored_third_party_pageerrors,
                                )
                        except Exception as dec_err:
                            err_msg = f"Decider error on {sg.id} turn {turn_guard}: {dec_err}"
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=None,
                                elem_obj=None,
                                resolved_loc=None,
                                outcome="llm_error",
                                err_detail=err_msg,
                            )
                            sg.status = "failed"
                            subgoal_statuses[sg.id] = "failed"
                            subgoal_outcomes.append(
                                _build_subgoal_outcome(
                                    sg,
                                    turns_used=turn_guard,
                                    steps_recorded=executed_count,
                                    failure_reason=_redact_text(err_msg, secret_literals),
                                )
                            )
                            return TAOExecutionTrace(
                                contract=working,
                                steps=executed_steps,
                                runtime_vars=runtime_vars,
                                subgoal_statuses=subgoal_statuses,
                                all_passed=False,
                                failure_reason=_redact_text(err_msg, secret_literals),
                                loop_breaker_triggered=loop_breaker_triggered,
                                recoverable_errors=recoverable_errors,
                                turn_records=turn_records,
                                subgoal_outcomes=subgoal_outcomes,
                                subgoal_aria_snapshots=subgoal_aria_snapshots,
                                vision_fallbacks_used=total_vision_fallbacks,
                            )

                    if decision.action == "subgoal_blocked":
                        reason_msg = f"SubGoal {sg.id} blocked: {decision.reason or 'unspecified'}"
                        # Before honoring subgoal_blocked from the fast text decider, escalate once to SoM Vision
                        # so the multimodal model can spot occluded controls (e.g. open datepickers/popups) or unlabeled icons.
                        if (
                            not turn_vision_used
                            and vision_fallbacks_in_sg < self._max_vision_fallbacks_per_subgoal
                            and (self._vision_decider is not None or isinstance(self._decider, LLMTAODecider))
                        ):
                            esc_msg = (
                                f"Text decider reported subgoal_blocked ({decision.reason or 'unspecified'}); "
                                "escalating to 1-shot SoM vision fallback to inspect for blocking overlays or missed controls."
                            )
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=decision,
                                elem_obj=None,
                                resolved_loc=None,
                                outcome="recoverable_error",
                                err_detail=esc_msg,
                                url_after=before.url,
                            )
                            recoverable_errors.append(esc_msg)
                            recoverable_feedback = esc_msg
                            pending_vision_trigger = "subgoal_blocked"
                            continue

                        _append_turn(
                            sg_obj=sg,
                            t_idx=turn_guard,
                            snap_before=before,
                            decision_obj=decision,
                            elem_obj=None,
                            resolved_loc=None,
                            outcome="subgoal_blocked",
                            err_detail=reason_msg,
                            url_after=before.url,
                            vision_used=turn_vision_used,
                            vis_trigger=turn_vision_trigger,
                        )
                        sg.status = "stalled" if loop_breaker_triggered else "failed"
                        subgoal_statuses[sg.id] = sg.status
                        subgoal_outcomes.append(
                            _build_subgoal_outcome(
                                sg,
                                turns_used=turn_guard,
                                steps_recorded=executed_count,
                                failure_reason=reason_msg,
                            )
                        )
                        return TAOExecutionTrace(
                            contract=working,
                            steps=executed_steps,
                            runtime_vars=runtime_vars,
                            subgoal_statuses=subgoal_statuses,
                            all_passed=False,
                            failure_reason=reason_msg,
                            loop_breaker_triggered=loop_breaker_triggered,
                            recoverable_errors=recoverable_errors,
                            turn_records=turn_records,
                            subgoal_outcomes=subgoal_outcomes,
                            subgoal_aria_snapshots=subgoal_aria_snapshots,
                            vision_fallbacks_used=total_vision_fallbacks,
                        )

                    if decision.action == "subgoal_done":
                        if not expects_error_state:
                            sg_5xx = [
                                {
                                    "kind": "http_5xx",
                                    "status": int(r.status),
                                    "method": str(r.method).upper(),
                                    "path": str(r.path),
                                    "url": str(r.url or r.path),
                                    "subgoal_id": sg.id,
                                }
                                for r in subgoal_responses
                                if int(r.status) >= 500
                            ]
                            if sg_5xx:
                                app_bug_signals.extend(sg_5xx)
                                bug_reason = _format_app_bug_reason(sg_5xx)
                                sg.status = "failed"
                                subgoal_statuses[sg.id] = "failed"
                                subgoal_outcomes.append(
                                    _build_subgoal_outcome(
                                        sg,
                                        turns_used=turn_guard,
                                        steps_recorded=executed_count,
                                        failure_reason=bug_reason,
                                    )
                                )
                                return TAOExecutionTrace(
                                    contract=working,
                                    steps=executed_steps,
                                    runtime_vars=runtime_vars,
                                    subgoal_statuses=subgoal_statuses,
                                    all_passed=False,
                                    failure_reason=bug_reason,
                                    loop_breaker_triggered=loop_breaker_triggered,
                                    recoverable_errors=recoverable_errors,
                                    turn_records=turn_records,
                                    subgoal_outcomes=subgoal_outcomes,
                                    subgoal_aria_snapshots=subgoal_aria_snapshots,
                                    vision_fallbacks_used=total_vision_fallbacks,
                                    app_bug_detected=True,
                                    app_bug_reason=bug_reason,
                                    app_bug_signals=app_bug_signals,
                                )
                        missing_required: list[str] = []
                        missing_details: list[str] = []
                        claimed_node_ids: set[str] = set()
                        for pc in sg.postconditions:
                            ev = await _bind_postcondition_evidence(
                                page,
                                pc,
                                before,
                                decision.evidence_node_ids,
                                subgoal_responses,
                                runtime_vars,
                                subgoal_start_url=subgoal_start_url,
                                subgoal_kind=sg.kind,
                                steps_recorded=executed_count,
                                initial_requested_url=working.start_url,
                                subgoal_added_keys=subgoal_added_keys,
                                claimed_node_ids=claimed_node_ids,
                                env_values=self._env_values,
                                filled_keys_in_subgoal=filled_keys_in_sg,
                                prior_entity_names=prior_entity_names,
                                subgoal_dialogs=subgoal_dialogs,
                            )
                            if ev is not None:
                                pc.verified_evidence = ev
                                if ev.get("node_id"):
                                    claimed_node_ids.add(str(ev["node_id"]))
                            elif pc.required:
                                missing_required.append(pc.id)
                                last_failed_pc = {
                                    "subgoal_id": sg.id,
                                    "id": pc.id,
                                    "kind": pc.kind,
                                    "description": pc.description,
                                    "expected_signals": list(pc.expected_signals or []),
                                }
                                self.last_failed_pc = last_failed_pc
                                missing_details.append(
                                    f"{pc.id} ({pc.kind}: {pc.description}; signals={pc.expected_signals})"
                                )

                        if not missing_required:
                            self._emit_audit(
                                "POSTCONDITION_BINDER",
                                "tao_runner.py::_bind_postcondition_evidence",
                                "pass",
                                subgoal_id=sg.id,
                                turn=turn_guard,
                                detail=f"Bound all {len(sg.postconditions)} postcondition(s)",
                            )
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=decision,
                                elem_obj=None,
                                resolved_loc=None,
                                outcome="subgoal_done",
                                url_after=before.url,
                                vision_used=turn_vision_used,
                                vis_trigger=turn_vision_trigger,
                            )
                            sg.status = "passed"
                            subgoal_statuses[sg.id] = "passed"
                            completed_summary.append(f"{sg.id} (passed): {sg.intent}")
                            subgoal_outcomes.append(
                                _build_subgoal_outcome(
                                    sg,
                                    turns_used=turn_guard,
                                    steps_recorded=executed_count,
                                    failure_reason=None,
                                )
                            )
                            break

                        done_sig = f"{before.url}|{sorted(decision.evidence_node_ids)}|{missing_required}"
                        if done_sig == last_done_sig:
                            consecutive_same_done += 1
                        else:
                            consecutive_same_done = 1
                            last_done_sig = done_sig

                        cand_nodes = [
                            f'{el.node_id} [{el.role}] "{el.name}"'
                            for el in before.elements
                            if el.role in _CONTENT_EVIDENCE_ROLES and (el.name or "").strip()
                        ][:6]
                        msg = (
                            f"Cannot finish {sg.id}: required postconditions lack live evidence: {missing_required}. "
                            f"Details: {'; '.join(missing_details)}. "
                            f"Visible content candidates: {cand_nodes}."
                        )
                        if consecutive_same_done >= 2:
                            msg += (
                                " WARNING: You repeated the exact same failing subgoal_done twice; "
                                "cite one of the visible content node_ids above or perform a corrective action."
                            )
                        _append_turn(
                            sg_obj=sg,
                            t_idx=turn_guard,
                            snap_before=before,
                            decision_obj=decision,
                            elem_obj=None,
                            resolved_loc=None,
                            outcome="postcondition_missing",
                            err_detail=msg,
                            url_after=before.url,
                            vision_used=turn_vision_used,
                            vis_trigger=turn_vision_trigger,
                        )
                        self._emit_audit(
                            "POSTCONDITION_BINDER",
                            "tao_runner.py::_bind_postcondition_evidence",
                            "fail",
                            subgoal_id=sg.id,
                            turn=turn_guard,
                            detail=msg[:300],
                        )
                        recoverable_errors.append(msg)
                        recoverable_feedback = msg
                        total_errors_or_missing_in_sg += 1
                        if total_errors_or_missing_in_sg >= 2 and vision_fallbacks_in_sg < self._max_vision_fallbacks_per_subgoal:
                            pending_vision_trigger = pending_vision_trigger or "repeated_error"
                        if executed_count >= eff_max_actions:
                            sg.status = "failed"
                            subgoal_statuses[sg.id] = "failed"
                            subgoal_outcomes.append(
                                _build_subgoal_outcome(
                                    sg,
                                    turns_used=turn_guard,
                                    steps_recorded=executed_count,
                                    failure_reason=msg,
                                )
                            )
                            return TAOExecutionTrace(
                                contract=working,
                                steps=executed_steps,
                                runtime_vars=runtime_vars,
                                subgoal_statuses=subgoal_statuses,
                                all_passed=False,
                                failure_reason=msg,
                                loop_breaker_triggered=loop_breaker_triggered,
                                recoverable_errors=recoverable_errors,
                                turn_records=turn_records,
                                subgoal_outcomes=subgoal_outcomes,
                                subgoal_aria_snapshots=subgoal_aria_snapshots,
                                vision_fallbacks_used=total_vision_fallbacks,
                            )
                        continue

                    if executed_count >= eff_max_actions:
                        budget_msg = f"SubGoal {sg.id} exceeded max_actions={eff_max_actions}"
                        _append_turn(
                            sg_obj=sg,
                            t_idx=turn_guard,
                            snap_before=before,
                            decision_obj=decision,
                            elem_obj=None,
                            resolved_loc=None,
                            outcome="budget_exhausted",
                            err_detail=budget_msg,
                            url_after=before.url,
                        )
                        sg.status = "stalled" if loop_breaker_triggered else "failed"
                        subgoal_statuses[sg.id] = sg.status
                        subgoal_outcomes.append(
                            _build_subgoal_outcome(
                                sg,
                                turns_used=turn_guard,
                                steps_recorded=executed_count,
                                failure_reason=budget_msg,
                            )
                        )
                        return TAOExecutionTrace(
                            contract=working,
                            steps=executed_steps,
                            runtime_vars=runtime_vars,
                            subgoal_statuses=subgoal_statuses,
                            all_passed=False,
                            failure_reason=budget_msg,
                            loop_breaker_triggered=loop_breaker_triggered,
                            recoverable_errors=recoverable_errors,
                            turn_records=turn_records,
                            subgoal_outcomes=subgoal_outcomes,
                            subgoal_aria_snapshots=subgoal_aria_snapshots,
                            vision_fallbacks_used=total_vision_fallbacks,
                        )

                    # Execute browser or DOM action
                    before_by_id = {el.node_id: el for el in before.elements}
                    elem: XRayElement | None = None
                    loc_spec: str | None = None
                    sanitized_template: str | None = None
                    secret_env_var: str | None = None
                    runtime_var_name: str | None = None

                    if decision.action in ("click", "fill", "select"):
                        if not decision.node_id or decision.node_id not in before_by_id:
                            msg = f"Node '{decision.node_id}' is not visible/hit-tested in current XRaySnapshot."
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=decision,
                                elem_obj=None,
                                resolved_loc=None,
                                outcome="recoverable_error",
                                err_detail=msg,
                                url_after=before.url,
                            )
                            recoverable_errors.append(msg)
                            recoverable_feedback = msg
                            total_errors_or_missing_in_sg += 1
                            if total_errors_or_missing_in_sg >= 2 and vision_fallbacks_in_sg < eff_max_vision_fallbacks:
                                pending_vision_trigger = pending_vision_trigger or "repeated_error"
                            continue
                        elem = before_by_id[decision.node_id]

                        # Guide clicks on read-only headings/text directly to a matching interactive link/button in the same snapshot
                        if decision.action == "click" and elem.role in ("heading", "text", "cell", "columnheader") and (elem.name or "").strip():
                            el_low = elem.name.strip().lower()
                            matching_interactive = next(
                                (
                                    cand
                                    for cand in before.elements
                                    if cand.role in ("link", "button")
                                    and (cand.name or "").strip().lower() == el_low
                                ),
                                None,
                            )
                            if matching_interactive is not None:
                                msg = (
                                    f"Node {elem.node_id} [{elem.role}] \"{elem.name}\" is read-only content. "
                                    f"Click the interactive [{matching_interactive.role}] {matching_interactive.node_id} "
                                    f"\"{matching_interactive.name}\" instead."
                                )
                                _append_turn(
                                    sg_obj=sg,
                                    t_idx=turn_guard,
                                    snap_before=before,
                                    decision_obj=decision,
                                    elem_obj=elem,
                                    resolved_loc=None,
                                    outcome="recoverable_error",
                                    err_detail=msg,
                                    url_after=before.url,
                                    vision_used=turn_vision_used,
                                    vis_trigger=turn_vision_trigger,
                                )
                                recoverable_errors.append(msg)
                                recoverable_feedback = msg
                                continue

                        # Deterministic already-filled guard: warn instead of re-filling an input that already holds target value
                        if decision.action == "fill":
                            curr_v = str(elem.states.get("current_value") or "").strip()
                            target_v_raw = (decision.value or "").strip()
                            if curr_v and curr_v != "[REDACTED]" and target_v_raw and not _ENV_TOKEN_RE.match(target_v_raw) and curr_v == target_v_raw:
                                msg = (
                                    f"Field {elem.node_id} \"{elem.name or elem.role}\" already has value=\"{curr_v}\". "
                                    "Do NOT re-fill it; advance to the remaining fields or submit button."
                                )
                                _append_turn(
                                    sg_obj=sg,
                                    t_idx=turn_guard,
                                    snap_before=before,
                                    decision_obj=decision,
                                    elem_obj=elem,
                                    resolved_loc=None,
                                    outcome="recoverable_error",
                                    err_detail=msg,
                                    url_after=before.url,
                                    vision_used=turn_vision_used,
                                    vis_trigger=turn_vision_trigger,
                                )
                                recoverable_errors.append(msg)
                                recoverable_feedback = msg
                                continue

                        # Deterministic non-editable guard before touching the page
                        if decision.action == "fill":
                            is_editable = bool(elem.states.get("editable")) or (
                                elem.role in _EDITABLE_ROLES
                                and not elem.states.get("disabled")
                                and not elem.states.get("readonly")
                            )
                            if not is_editable:
                                msg = (
                                    f"Rejected fill on non-editable element {elem.node_id} "
                                    f"(role={elem.role!r}, name={elem.name!r})."
                                )
                                _append_turn(
                                    sg_obj=sg,
                                    t_idx=turn_guard,
                                    snap_before=before,
                                    decision_obj=decision,
                                    elem_obj=elem,
                                    resolved_loc=None,
                                    outcome="recoverable_error",
                                    err_detail=msg,
                                    url_after=before.url,
                                )
                                recoverable_errors.append(msg)
                                recoverable_feedback = msg
                                total_errors_or_missing_in_sg += 1
                                if total_errors_or_missing_in_sg >= 2 and vision_fallbacks_in_sg < self._max_vision_fallbacks_per_subgoal:
                                    pending_vision_trigger = pending_vision_trigger or "repeated_error"
                                continue

                        action_sig = f"{decision.action}:{elem.stable_key}:{decision.value or ''}"
                        if (before.url, action_sig) in blocked_zero_delta_sigs:
                            loop_msg = f"Loop breaker stalled {sg.id}: repeated zero-delta action '{action_sig}'"
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=decision,
                                elem_obj=elem,
                                resolved_loc=None,
                                outcome="loop_broken",
                                err_detail=loop_msg,
                                url_after=before.url,
                            )
                            sg.status = "stalled"
                            subgoal_statuses[sg.id] = "stalled"
                            subgoal_outcomes.append(
                                _build_subgoal_outcome(
                                    sg,
                                    turns_used=turn_guard,
                                    steps_recorded=executed_count,
                                    failure_reason=_redact_text(loop_msg, secret_literals),
                                )
                            )
                            return TAOExecutionTrace(
                                contract=working,
                                steps=executed_steps,
                                runtime_vars=runtime_vars,
                                subgoal_statuses=subgoal_statuses,
                                all_passed=False,
                                failure_reason=_redact_text(loop_msg, secret_literals),
                                loop_breaker_triggered=True,
                                recoverable_errors=recoverable_errors,
                                turn_records=turn_records,
                                subgoal_outcomes=subgoal_outcomes,
                                subgoal_aria_snapshots=subgoal_aria_snapshots,
                                vision_fallbacks_used=total_vision_fallbacks,
                            )

                        try:
                            loc, loc_spec = await resolve_xray_locator(page, elem)
                        except ValueError as loc_err:
                            msg = str(loc_err)
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=decision,
                                elem_obj=elem,
                                resolved_loc=None,
                                outcome="recoverable_error",
                                err_detail=msg,
                                url_after=before.url,
                            )
                            recoverable_errors.append(msg)
                            recoverable_feedback = msg
                            total_errors_or_missing_in_sg += 1
                            if total_errors_or_missing_in_sg >= 2 and vision_fallbacks_in_sg < eff_max_vision_fallbacks:
                                pending_vision_trigger = pending_vision_trigger or "repeated_error"
                            continue

                        action_err: str | None = None
                        try:
                            if decision.action == "click":
                                await loc.click(timeout=_DOM_ACTION_TIMEOUT_MS)
                                if (
                                    elem is not None
                                    and elem.role in ("link", "heading", "listitem", "cell", "article")
                                    and len((elem.name or "").strip()) >= 4
                                ):
                                    prior_entity_names.append(elem.name.strip())
                            elif decision.action == "fill":
                                live_val, sanitized_template, secret_env_var, runtime_var_name = _resolve_input_value(
                                    decision.value or "",
                                    env_values=self._env_values,
                                    run_slug=run_slug,
                                    runtime_vars=runtime_vars,
                                )
                                await loc.fill(live_val, timeout=_DOM_ACTION_TIMEOUT_MS)
                                if elem is not None and elem.stable_key:
                                    filled_keys_in_sg.add(elem.stable_key)
                            elif decision.action == "select":
                                live_val, sanitized_template, secret_env_var, runtime_var_name = _resolve_input_value(
                                    decision.value or "",
                                    env_values=self._env_values,
                                    run_slug=run_slug,
                                    runtime_vars=runtime_vars,
                                )
                                sel_ok, actual_label, sel_err = await _select_option_smart(
                                    loc, live_val, timeout_ms=_DOM_ACTION_TIMEOUT_MS
                                )
                                if not sel_ok:
                                    action_err = sel_err or f"select_option failed for {live_val!r}"
                                elif secret_env_var is None and runtime_var_name is None and actual_label:
                                    sanitized_template = actual_label
                        except Exception as act_exc:
                            raw_err = str(act_exc)
                            err_lines = [ln.strip() for ln in raw_err.splitlines() if ln.strip()]
                            first_line = err_lines[0][:240] if err_lines else type(act_exc).__name__
                            intercept_lines = [
                                ln[:220]
                                for ln in err_lines[1:]
                                if any(
                                    tok in ln.lower()
                                    for tok in (
                                        "intercepts pointer events",
                                        "element is not visible",
                                        "outside of the viewport",
                                        "element is disabled",
                                        "waiting for",
                                    )
                                )
                            ][:2]
                            action_err = f"Playwright {decision.action} failed: {type(act_exc).__name__}: {first_line}"
                            if intercept_lines:
                                action_err += " | Call log: " + " ; ".join(intercept_lines)
                            if decision.action == "click":
                                ic_info = await diagnose_click_interception(page, elem)
                                active_el = ic_info.get("active_element") or ""
                                overlays = ic_info.get("overlays") or []
                                is_intercepted = any("intercepts pointer events" in ln.lower() for ln in intercept_lines) or bool(overlays)
                                if active_el or overlays:
                                    action_err += f" | activeElement={active_el or 'none'} overlays={overlays}"
                                if is_intercepted:
                                    action_err += (
                                        ' | Blocking overlay/popover detected: Escape may not close it. '
                                        'Many datepickers and dropdowns only close on blur—try `press` with `key: "Tab"` (or `"Enter"`) '
                                        'OR click a neutral non-interactive area (like a visible page heading outside the popup) to dismiss it, '
                                        'then verify any previously filled field still holds its value.'
                                    )
                                    if eff_max_vision_fallbacks < 2:
                                        eff_max_vision_fallbacks = 2
                                    if vision_fallbacks_in_sg < eff_max_vision_fallbacks:
                                        pending_vision_trigger = pending_vision_trigger or "repeated_error"

                        if action_err is not None:
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=decision,
                                elem_obj=elem,
                                resolved_loc=loc_spec,
                                outcome="recoverable_error",
                                err_detail=action_err,
                                url_after=before.url,
                                vision_used=turn_vision_used,
                                vis_trigger=turn_vision_trigger,
                            )
                            recoverable_errors.append(action_err)
                            recoverable_feedback = action_err
                            total_errors_or_missing_in_sg += 1
                            if total_errors_or_missing_in_sg >= 2 and vision_fallbacks_in_sg < eff_max_vision_fallbacks:
                                pending_vision_trigger = pending_vision_trigger or "repeated_error"
                            continue
                    else:
                        action_sig = f"{decision.action}:{decision.key or decision.direction or decision.url or ''}"
                        if (before.url, action_sig) in blocked_zero_delta_sigs:
                            loop_msg = f"Loop breaker stalled {sg.id}: repeated zero-delta action '{action_sig}'"
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=decision,
                                elem_obj=None,
                                resolved_loc=None,
                                outcome="loop_broken",
                                err_detail=loop_msg,
                                url_after=before.url,
                            )
                            sg.status = "stalled"
                            subgoal_statuses[sg.id] = "stalled"
                            subgoal_outcomes.append(
                                _build_subgoal_outcome(
                                    sg,
                                    turns_used=turn_guard,
                                    steps_recorded=executed_count,
                                    failure_reason=_redact_text(loop_msg, secret_literals),
                                )
                            )
                            return TAOExecutionTrace(
                                contract=working,
                                steps=executed_steps,
                                runtime_vars=runtime_vars,
                                subgoal_statuses=subgoal_statuses,
                                all_passed=False,
                                failure_reason=_redact_text(loop_msg, secret_literals),
                                loop_breaker_triggered=True,
                                recoverable_errors=recoverable_errors,
                                turn_records=turn_records,
                                subgoal_outcomes=subgoal_outcomes,
                                subgoal_aria_snapshots=subgoal_aria_snapshots,
                                vision_fallbacks_used=total_vision_fallbacks,
                            )
                        nav_action_err: str | None = None
                        try:
                            if decision.action == "press":
                                await page.keyboard.press(decision.key or "Enter")
                            elif decision.action == "click_xy":
                                if decision.x is None or decision.y is None:
                                    nav_action_err = "click_xy action requires integer x and y coordinates."
                                else:
                                    await page.mouse.click(int(decision.x), int(decision.y))
                            elif decision.action == "scroll":
                                sc_dir = (decision.direction or "down").lower()
                                if sc_dir == "up":
                                    await page.evaluate("() => window.scrollBy(0, -Math.round(window.innerHeight * 0.75))")
                                elif sc_dir == "top":
                                    await page.evaluate("() => window.scrollTo(0, 0)")
                                elif sc_dir == "bottom":
                                    await page.evaluate(
                                        "() => window.scrollTo(0, document.body.scrollHeight || document.documentElement.scrollHeight)"
                                    )
                                else:
                                    await page.evaluate("() => window.scrollBy(0, Math.round(window.innerHeight * 0.75))")
                            elif decision.action == "reload":
                                await page.reload(wait_until="domcontentloaded", timeout=_NAV_ACTION_TIMEOUT_MS)
                            elif decision.action == "go_back":
                                await page.go_back(wait_until="domcontentloaded", timeout=_NAV_ACTION_TIMEOUT_MS)
                            elif decision.action == "navigate":
                                if not decision.url:
                                    nav_action_err = "navigate action requires a non-empty url."
                                else:
                                    await page.goto(
                                        decision.url, wait_until="domcontentloaded", timeout=_NAV_ACTION_TIMEOUT_MS
                                    )
                        except Exception as nav_exc:
                            first_line = str(nav_exc).splitlines()[0][:240] if str(nav_exc) else type(nav_exc).__name__
                            nav_action_err = f"Playwright {decision.action} failed: {type(nav_exc).__name__}: {first_line}"

                        if nav_action_err is not None:
                            _append_turn(
                                sg_obj=sg,
                                t_idx=turn_guard,
                                snap_before=before,
                                decision_obj=decision,
                                elem_obj=None,
                                resolved_loc=None,
                                outcome="recoverable_error",
                                err_detail=nav_action_err,
                                url_after=before.url,
                            )
                            recoverable_errors.append(nav_action_err)
                            recoverable_feedback = nav_action_err
                            continue

                    await tracker.wait_for_settle(
                        page,
                        quiet_ms=self._quiet_ms,
                        timeout_ms=self._settle_timeout_ms,
                    )
                    after = await capture_xray_snapshot(page)
                    step_tel = tracker.drain_step_telemetry()
                    subgoal_responses.extend(step_tel.responses)
                    subgoal_dialogs.extend(step_tel.dialogs)
                    diff = compute_xray_diff(before, after, step_tel)
                    for added_el in diff.added:
                        subgoal_added_keys.add(added_el.stable_key)
                    for ch_mut in diff.changed:
                        for a_el in after.elements:
                            if a_el.node_id == ch_mut.node_id:
                                subgoal_added_keys.add(a_el.stable_key)
                                break
                    consecutive_same_done = 0
                    last_done_sig = None
                    last_diff = diff
                    last_telemetry = step_tel
                    executed_count += 1
                    global_step_idx += 1

                    # Deterministic loop-breaker accounting (1-step repeats + 2-step A->B->A->B cycles)
                    turn_outcome: TAOTurnOutcome = "ok"
                    turn_err: str | None = None
                    sig_key = (before.url, action_sig)
                    recent_step_sigs.append((before.url, action_sig, after.url))
                    is_two_step_cycle = (
                        len(recent_step_sigs) >= 4
                        and recent_step_sigs[-4:-2] == recent_step_sigs[-2:]
                        and recent_step_sigs[-1][2] == recent_step_sigs[-4][0]
                    )
                    if is_two_step_cycle:
                        loop_breaker_triggered = True
                        blocked_zero_delta_sigs.add((recent_step_sigs[-2][0], recent_step_sigs[-2][1]))
                        blocked_zero_delta_sigs.add((recent_step_sigs[-1][0], recent_step_sigs[-1][1]))
                        msg = (
                            f"Loop breaker: detected repeating 2-step cycle "
                            f"[{recent_step_sigs[-2][1]} -> {recent_step_sigs[-1][1]}] returning to the same URL; "
                            "repeating this cycle is now blocked."
                        )
                        recoverable_errors.append(msg)
                        recoverable_feedback = msg
                        turn_outcome = "loop_broken"
                        turn_err = msg
                        if vision_fallbacks_in_sg < self._max_vision_fallbacks_per_subgoal:
                            pending_vision_trigger = "loop_broken"
                    elif not diff.has_meaningful_delta:
                        if turn_vision_used:
                            if eff_max_vision_fallbacks < 2:
                                eff_max_vision_fallbacks = 2
                            consecutive_zero_delta_turns = 0
                        else:
                            consecutive_zero_delta_turns += 1
                        if decision.action == "press" and (decision.key or "").lower() == "escape":
                            ic_info = await diagnose_click_interception(page, None)
                            if ic_info.get("overlays") or ic_info.get("active_element"):
                                esc_hint = (
                                    f"Escape did NOT close the blocking overlay (activeElement={ic_info.get('active_element') or 'none'}, "
                                    f"overlays={ic_info.get('overlays') or []}). Many datepickers and dropdowns only close on blur—"
                                    'try `press` with `key: "Tab"` (or `"Enter"`) OR click a neutral non-interactive area '
                                    "(like a visible page heading outside the popup) to dismiss it, then verify the previously filled field still holds its value."
                                )
                                recoverable_feedback = f"{recoverable_feedback} {esc_hint}".strip()
                                if not turn_vision_used and vision_fallbacks_in_sg < eff_max_vision_fallbacks:
                                    pending_vision_trigger = pending_vision_trigger or "zero_delta"
                        if consecutive_zero_delta_turns >= 2 and vision_fallbacks_in_sg < eff_max_vision_fallbacks:
                            pending_vision_trigger = pending_vision_trigger or "zero_delta"
                        zero_delta_counts[sig_key] = zero_delta_counts.get(sig_key, 0) + 1
                        if zero_delta_counts[sig_key] >= 2:
                            loop_breaker_triggered = True
                            blocked_zero_delta_sigs.add(sig_key)
                            msg = (
                                f"Loop breaker: action '{action_sig}' produced has_meaningful_delta=False "
                                "twice consecutively; repeating it is now blocked."
                            )
                            recoverable_errors.append(msg)
                            recoverable_feedback = msg
                            turn_outcome = "loop_broken"
                            turn_err = msg
                            if vision_fallbacks_in_sg < self._max_vision_fallbacks_per_subgoal:
                                pending_vision_trigger = "loop_broken"
                    else:
                        zero_delta_counts.pop(sig_key, None)
                        consecutive_zero_delta_turns = 0

                    # Universal zero-delta / blocked-submit click diagnostics (HTML5 :invalid, hit-point occlusion, JS dialogs)
                    same_path_after_submit = (
                        (decision.action == "click" or (decision.action == "press" and (decision.key or "").lower() == "enter"))
                        and urlsplit(after.url).path == urlsplit(before.url).path
                    )
                    if (decision.action == "click" and not diff.has_meaningful_delta) or same_path_after_submit:
                        click_diag = await diagnose_zero_delta_click(page, elem, step_tel)
                        if not diff.has_meaningful_delta or "HTML5 form validation blocked submit" in click_diag or "JS dialog handled" in click_diag:
                            if not recoverable_feedback:
                                recoverable_feedback = click_diag
                            else:
                                recoverable_feedback = f"{recoverable_feedback} {click_diag}"
                            if not diff.has_meaningful_delta and not turn_err:
                                turn_err = click_diag

                    # Universal same-form empty-input hint ONLY when zero delta occurred (never after a successful SPA submit that reset inputs!)
                    if same_path_after_submit and not diff.has_meaningful_delta and turn_outcome != "loop_broken":
                        empty_editable = [
                            f'{el.node_id} "{el.name or el.role}"'
                            for el in after.elements
                            if el.states.get("editable")
                            and el.role in ("textbox", "searchbox", "spinbutton")
                            and str(el.states.get("current_value") or "") == ""
                        ]
                        if empty_editable:
                            hint_msg = (
                                "Note: form submission remained on the same page while editable input(s) "
                                f"[{', '.join(empty_editable)}] are currently empty (value=\"\")."
                            )
                            if not recoverable_feedback:
                                recoverable_feedback = hint_msg
                            else:
                                recoverable_feedback = f"{recoverable_feedback} {hint_msg}"
                            recoverable_errors.append(hint_msg)
                            if not turn_err:
                                turn_err = hint_msg

                    _append_turn(
                        sg_obj=sg,
                        t_idx=turn_guard,
                        snap_before=before,
                        decision_obj=decision,
                        elem_obj=elem,
                        resolved_loc=loc_spec,
                        outcome=turn_outcome,
                        err_detail=turn_err,
                        url_after=after.url,
                        diff_obj=diff,
                        tel_obj=step_tel,
                        vision_used=turn_vision_used,
                        vis_trigger=turn_vision_trigger,
                    )

                    executed_steps.append(
                        ExecutedTAOStep(
                            step_index=global_step_idx,
                            subgoal_id=sg.id,
                            action=decision.action,
                            locator_spec=loc_spec,
                            element_role=elem.role if elem else None,
                            element_name=elem.name if elem else None,
                            element_zone=elem.zone if elem else None,
                            element_name_source=elem.name_source if elem else None,
                            element_test_id=elem.test_id if elem else None,
                            element_test_id_attr=elem.test_id_attr if elem else None,
                            element_css_fallback=elem.css_fallback if elem else None,
                            input_template=sanitized_template,
                            secret_env_var=secret_env_var,
                            runtime_var_name=runtime_var_name,
                            key=decision.key if decision.action == "press" else None,
                            direction=decision.direction if decision.action == "scroll" else None,
                            url=decision.url if decision.action == "navigate" else None,
                            before_url=before.url,
                            after_url=after.url,
                            has_meaningful_delta=diff.has_meaningful_delta,
                            telemetry_statuses=[
                                {"method": r.method, "path": r.path, "status": r.status}
                                for r in step_tel.responses
                            ],
                            dialogs_handled=[
                                {"type": d.dialog_type, "message": d.message}
                                for d in step_tel.dialogs
                            ],
                        )
                    )
                    actions_taken_in_sg.append(
                        f"#{executed_count} {decision.action}({loc_spec or decision.key or decision.url or ''}) "
                        f"delta={diff.has_meaningful_delta}"
                    )

                    # Fail closed immediately on HTTP >= 500 or uncaught pageerror for happy-path goals
                    step_bug_sigs, step_ignored_pe = _extract_step_app_bug_signals(
                        step_tel, subgoal_id=sg.id, page_url=after.url, phase=sg.id
                    )
                    if step_ignored_pe:
                        ignored_third_party_pageerrors.extend(step_ignored_pe)
                    self._emit_audit(
                        "BROWSER_EXPLORER",
                        "tao_runner.py::TAORunner.run",
                        "fail" if (step_bug_sigs and not expects_error_state) else ("retry" if turn_outcome != "ok" else "pass"),
                        subgoal_id=sg.id,
                        turn=turn_guard,
                        detail=f"act={decision.action} loc={loc_spec or ''} vis={turn_vision_used}({turn_vision_trigger}) out={turn_outcome}",
                    )
                    if step_bug_sigs and not expects_error_state:
                        app_bug_signals.extend(step_bug_sigs)
                        bug_reason = _format_app_bug_reason(step_bug_sigs)
                        sg.status = "failed"
                        subgoal_statuses[sg.id] = "failed"
                        subgoal_outcomes.append(
                            _build_subgoal_outcome(
                                sg,
                                turns_used=turn_guard,
                                steps_recorded=executed_count,
                                failure_reason=bug_reason,
                            )
                        )
                        return TAOExecutionTrace(
                            contract=working,
                            steps=executed_steps,
                            runtime_vars=runtime_vars,
                            subgoal_statuses=subgoal_statuses,
                            all_passed=False,
                            failure_reason=bug_reason,
                            loop_breaker_triggered=loop_breaker_triggered,
                            recoverable_errors=recoverable_errors,
                            turn_records=turn_records,
                            subgoal_outcomes=subgoal_outcomes,
                            subgoal_aria_snapshots=subgoal_aria_snapshots,
                            vision_fallbacks_used=total_vision_fallbacks,
                            app_bug_detected=True,
                            app_bug_reason=bug_reason,
                            app_bug_signals=app_bug_signals,
                            ignored_third_party_pageerrors=ignored_third_party_pageerrors,
                            last_failed_pc=last_failed_pc,
                        )

                if sg.status != "passed":
                    budget_fail = f"SubGoal {sg.id} did not reach passed state within turn budget."
                    sg.status = "stalled" if loop_breaker_triggered else "failed"
                    subgoal_statuses[sg.id] = sg.status
                    subgoal_outcomes.append(
                        _build_subgoal_outcome(
                            sg,
                            turns_used=turn_guard,
                            steps_recorded=executed_count,
                            failure_reason=budget_fail,
                        )
                    )
                    return TAOExecutionTrace(
                        contract=working,
                        steps=executed_steps,
                        runtime_vars=runtime_vars,
                        subgoal_statuses=subgoal_statuses,
                        all_passed=False,
                        failure_reason=budget_fail,
                        loop_breaker_triggered=loop_breaker_triggered,
                        recoverable_errors=recoverable_errors,
                        turn_records=turn_records,
                        subgoal_outcomes=subgoal_outcomes,
                        subgoal_aria_snapshots=subgoal_aria_snapshots,
                        vision_fallbacks_used=total_vision_fallbacks,
                        ignored_third_party_pageerrors=ignored_third_party_pageerrors,
                        last_failed_pc=last_failed_pc,
                    )

            return TAOExecutionTrace(
                contract=working,
                steps=executed_steps,
                runtime_vars=runtime_vars,
                subgoal_statuses=subgoal_statuses,
                all_passed=True,
                failure_reason=None,
                loop_breaker_triggered=loop_breaker_triggered,
                recoverable_errors=recoverable_errors,
                turn_records=turn_records,
                subgoal_outcomes=subgoal_outcomes,
                subgoal_aria_snapshots=subgoal_aria_snapshots,
                vision_fallbacks_used=total_vision_fallbacks,
                ignored_third_party_pageerrors=ignored_third_party_pageerrors,
                last_failed_pc=None,
            )
        finally:
            tracker.detach()
