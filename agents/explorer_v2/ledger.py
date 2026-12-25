"""Magentic-One Progress Ledger + browser-use terminal contract for FlowExplorerV2."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from agents.explorer_v2.tool_guards import GuardDecision, ToolGuards
from schemas import MilestoneState
from utils.outcome_tracker import OutcomeTracker

_VOLATILE_AX_ATTR_RE = re.compile(r"\s*\[(?:ref|cursor|box)=[^\]]+\]")
_MODAL_ROLES = frozenset({"dialog", "alertdialog"})
_CONTAINER_ROLES = frozenset({"table", "grid", "list", "listitem", "row", "region", "status", "alert"})
_MILESTONE_ACTION_VERB_RE = re.compile(
    r"\b(?:create|add|type|enter|fill|search|mark|complete|check|uncheck|toggle|"
    r"filter|sort|hover|reveal|delete|remove|select|choose|click|open|navigate|"
    r"proceed|checkout|submit|log\s*in|sign\s*in|update|edit|save|close|dismiss|"
    r"trigger|accept)\b",
    re.I,
)
_MILESTONE_PURE_VERIFY_RE = re.compile(r"^\s*(?:and\s+)?(?:verify|confirm|ensure|assert)\b", re.I)
_FILTER_SEARCH_TARGET_RE = re.compile(r"\b(?:filter|search|find|query|lookup)\b", re.I)
_MUTATING_GOAL_CLAUSE_RE = re.compile(
    r"\b(?:create|add\s+(?:a\s+|an\s+|new\s+|to\s+cart)|submit|checkout|place\s+order|"
    r"finish\s+order|complete\s+(?:the\s+)?(?:order|checkout|purchase|wizard|form|onboarding)|"
    r"update|edit|delete|remove|save|confirm|register|sign\s*up)\b",
    re.I,
)
_CREATE_ONLY_CLAUSE_RE = re.compile(r"\bcreate\b", re.I)
_TYPE_FILTER_CLAUSE_RE = re.compile(r"\b(?:type|enter|fill|search|filter)\b", re.I)


# Matches double-quoted literals OR single-quoted literals while preserving internal contractions (e.g. 'It's gone!')
_QUOTED_LITERAL_RE = re.compile(
    r"""(?<![A-Za-z0-9])(?:"([^"\n]{1,80})"|'((?:[^'\n]|(?<=[A-Za-z])'(?=[A-Za-z])){1,80})'(?![A-Za-z0-9]))"""
)
_PURE_VERIFY_PREFIX_RE = re.compile(
    r"^\s*(?:and\s+|then\s+)?(?:verify|confirm|ensure|assert|check\s+that|make\s+sure)\b",
    re.I,
)
_CLAUSE_GENERIC_TOKENS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "then", "open",
    "page", "verify", "check", "click", "button", "link", "named", "called",
    "item", "items", "list", "state", "field", "form", "tab", "box", "input",
    "value", "text", "name", "type", "enter", "fill", "select", "choose", "switch",
    "mark", "show", "shown", "appears", "appear", "visible", "loads", "load",
    "content", "heading", "updated", "new", "first", "second", "two", "all",
    "matching", "result", "results", "option", "dropdown", "modal", "dialog",
    "record", "row", "table", "their", "its", "site", "now", "not", "while",
    "after", "before", "when", "using", "proceed", "navigate", "complete",
    "finish", "add", "create", "submit", "confirm", "update", "edit", "delete",
    "remove", "save", "close", "dismiss", "accept", "press", "use", "get",
    "set", "run", "view", "see", "has", "have", "are", "was", "were", "can",
    "will", "should", "must", "only", "back", "next", "previous", "current",
    "empty", "reflects", "shows", "displays", "contains", "still", "longer",
})


def _mask_quotes_and_parens(text: str) -> tuple[str, dict[str, str]]:
    """Mask quoted strings and balanced parenthetical groups so clause splitting never breaks inside them."""
    placeholders: dict[str, str] = {}

    def _mask_q(match: re.Match[str]) -> str:
        key = f"__Q{len(placeholders)}__"
        placeholders[key] = match.group(0)
        return key

    masked = _QUOTED_LITERAL_RE.sub(_mask_q, text)

    # Mask simple balanced (...) parameter lists (e.g. "(First Name 'A', Age '32')")
    def _mask_p(match: re.Match[str]) -> str:
        key = f"__P{len(placeholders)}__"
        placeholders[key] = match.group(0)
        return key

    masked = re.sub(r"\([^()\n]{2,300}\)", _mask_p, masked)
    return masked, placeholders


def _unmask_placeholders(text: str, placeholders: dict[str, str]) -> str:
    out = text
    # Unmask parens first, then quotes inside them
    for k in sorted(placeholders.keys(), key=lambda x: (0 if x.startswith("__P") else 1, x)):
        out = out.replace(k, placeholders[k])
    return out


def extract_goal_clauses(workflow: str) -> list[dict[str, Any]]:
    """Split a user goal into ordered sequential clauses without relying on a hardcoded verb list.

    Returns list of dicts: {clause, is_verify, quoted_literals, distinctive_tokens}.
    """
    if not workflow or not workflow.strip():
        return []
    masked, placeholders = _mask_quotes_and_parens(workflow.strip())
    raw_clauses = re.split(
        r"\s*(?:(?<=[.!?])\s+|->|→|;|,\s*(?:and\s+then|then)\b|\band\s+then\b|\bthen\b|,|\band\s+(?=[A-Za-z]+\s+(?:__Q\d+__|the\b|a\b|an\b|it\b|its\b|their\b|to\b|on\b|in\b|for\b|by\b|with\b)))",
        masked,
        flags=re.I,
    )
    clauses: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_clauses):
        clause = _unmask_placeholders(raw.strip(), placeholders).strip().rstrip(".,;:")
        clause = re.sub(r"^(?:and\s+then|and|then)\s+", "", clause, flags=re.I).strip()
        if not clause or len(clause) < 3:
            continue
        # Skip bare leading "Open <app>" navigation preamble when more clauses follow
        if idx == 0 and re.match(r"^\s*open\s+\S+(?:\s+\S+)?$", clause, re.I) and len(raw_clauses) > 1:
            continue
        is_verify = bool(_PURE_VERIFY_PREFIX_RE.match(clause))
        quoted = extract_goal_quoted_literals(clause)
        words = [
            w.lower()
            for w in re.findall(r"[A-Za-z0-9]{3,}", clause)
            if w.lower() not in _CLAUSE_GENERIC_TOKENS
        ]
        # Skip trivial 1-word non-quoted fragments unless they carry a quoted literal
        if not quoted and len(clause.split()) < 2:
            continue
        clauses.append({
            "clause": clause,
            "is_verify": is_verify,
            "quoted_literals": quoted,
            "distinctive_tokens": list(dict.fromkeys(words))[:8],
        })
    return clauses


def extract_goal_quoted_literals(text: str) -> list[str]:
    """Deterministically extract explicit single- or double-quoted literals from goal text."""
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _QUOTED_LITERAL_RE.finditer(text):
        lit = (m.group(1) if m.group(1) is not None else (m.group(2) or "")).strip()
        if not lit:
            continue
        # Skip pure punctuation/whitespace
        if not re.search(r"[A-Za-z0-9]", lit):
            continue
        low = lit.lower()
        if low not in seen:
            seen.add(low)
            out.append(lit)
    return out


def detect_overwritten_type_without_submit(
    actions: list[dict[str, Any]],
    *,
    current_target: dict[str, Any],
    current_submit: bool,
    before_snapshot: str,
    after_snapshot: str,
    before_url: str,
    after_url: str,
) -> Optional[str]:
    """Detect consecutive `type(..., submit=False)` calls on the same textbox with zero new DOM item/URL delta."""
    if current_submit or not actions:
        return None
    if ToolGuards.normalize_url(before_url) != ToolGuards.normalize_url(after_url):
        return None
    cur_role = str(current_target.get("role") or "").strip().lower()
    cur_name = str(current_target.get("name") or "").strip().lower()
    cur_ref = str(current_target.get("ref") or "").strip()
    if cur_role not in ("textbox", "searchbox", "spinbutton", "combobox"):
        return None

    # Inspect the immediately preceding executed action
    prev = actions[-1]
    prev_act_obj = prev.get("action") if isinstance(prev.get("action"), dict) else {}
    prev_kind = str(prev_act_obj.get("action") or "").strip().lower()
    if prev_kind != "type" or bool(prev_act_obj.get("submit")):
        return None
    prev_tgt = prev.get("target") if isinstance(prev.get("target"), dict) else {}
    prev_role = str(prev_tgt.get("role") or "").strip().lower()
    prev_name = str(prev_tgt.get("name") or "").strip().lower()
    prev_ref = str(prev_tgt.get("ref") or "").strip()
    same_target = (cur_ref and cur_ref == prev_ref) or (cur_role == prev_role and cur_name == prev_name)
    if not same_target:
        return None

    # Check whether any non-textbox structural item/row/listitem was added between before and after
    def _non_input_lines(snap: str) -> set[str]:
        out: set[str] = set()
        for ln in (snap or "").splitlines():
            clean = _VOLATILE_AX_ATTR_RE.sub("", ln).strip().lower()
            if not clean or clean.startswith(("### ", "```", "page url:", "- page ")):
                continue
            if re.match(r"^-\s+(?:textbox|searchbox|spinbutton)\b", clean):
                continue
            out.add(clean)
        return out

    added_structural = _non_input_lines(after_snapshot) - _non_input_lines(before_snapshot)
    if added_structural:
        return None

    return (
        "OVERWRITTEN_INPUT_DETECTED: Your previous typed value was overwritten with submit=False "
        "and no item was created or submitted — retry with submit=True or press_key('Enter')."
    )


def verify_finish_evidence(
    workflow: str,
    actions: list[dict[str, Any]],
    milestones: list[MilestoneState] | None = None,
    *,
    final_snapshot: str = "",
    final_url: str = "",
) -> list[str]:
    """Deterministically verify that recorded actions + state deltas cover all goal clauses and quoted literals.

    Returns a list of unmet evidence reasons (empty list means evidence is sufficient).
    """
    reasons: list[str] = []
    wf = (workflow or "").strip()
    if not wf:
        return reasons

    # 1. Existing mutating-intent guard (catches filter-only traces for create/submit/update/delete goals)
    requires_create = bool(re.search(r"\bcreate\s+(?:a\s+|an\s+|new\s+)?\w+", wf, re.I))
    requires_checkout_or_submit = bool(
        re.search(
            r"\b(?:submit|proceed\s+to\s+checkout|place\s+order|finish\s+order|confirm\s+submission|"
            r"complete\s+(?:the\s+)?(?:checkout|order|purchase|wizard|form|onboarding)|register|sign\s*up)\b",
            wf,
            re.I,
        )
    )
    requires_update_or_delete = bool(re.search(r"\b(?:update|edit|delete|remove)\b", wf, re.I))
    requires_mutation = requires_create or requires_checkout_or_submit or requires_update_or_delete

    if requires_mutation and not actions:
        reasons.append("zero browser actions were executed for a state-mutating workflow goal")
        return reasons

    non_filter_mutating_actions = 0
    submit_or_button_clicks = 0
    url_or_dialog_transitions = 0

    # Build searchable action evidence corpus for literal & clause coverage checks
    action_blobs: list[str] = []
    post_delta_blobs: list[str] = []

    for step in actions:
        act_obj = step.get("action") if isinstance(step.get("action"), dict) else {}
        act_kind = str(act_obj.get("action") or step.get("action") or "").strip().lower()
        tgt = step.get("target") if isinstance(step.get("target"), dict) else {}
        tgt_role = str(tgt.get("role") or "").strip().lower()
        tgt_name = str(tgt.get("name") or "").strip()
        tgt_anchor = str(tgt.get("container_anchor_text") or "").strip()
        is_filter_target = bool(
            tgt_role in ("textbox", "searchbox", "spinbutton")
            and _FILTER_SEARCH_TARGET_RE.search(tgt_name)
        )
        before_url = str(step.get("before_url") or "")
        after_url = str(step.get("after_url") or "")
        if before_url and after_url and before_url != after_url:
            url_or_dialog_transitions += 1
        dlgs = step.get("dialog_events") or []
        if dlgs:
            url_or_dialog_transitions += 1
        if act_kind in ("select", "handle_dialog"):
            non_filter_mutating_actions += 1
        elif act_kind == "fill_form":
            if not is_filter_target:
                non_filter_mutating_actions += 1
        elif act_kind == "type":
            if not is_filter_target:
                non_filter_mutating_actions += 1
            if act_obj.get("submit"):
                submit_or_button_clicks += 1
        elif act_kind == "click":
            if tgt_role in ("checkbox", "radio", "switch", "option", "menuitem", "menuitemcheckbox", "menuitemradio"):
                non_filter_mutating_actions += 1
            elif tgt_role in ("button", "link", "generic", "label") and not is_filter_target:
                submit_or_button_clicks += 1
                non_filter_mutating_actions += 1

        dlg_msgs = " ".join(str(d.get("message") or "") for d in dlgs if isinstance(d, dict))
        blob = " ".join(
            str(x)
            for x in (
                act_kind,
                tgt_role,
                tgt_name,
                tgt_anchor,
                act_obj.get("text") or "",
                act_obj.get("option_value") or "",
                act_obj.get("search_query") or "",
                act_obj.get("key") or "",
                dlg_msgs,
                after_url,
            )
            if x
        ).lower()
        action_blobs.append(blob)

        b_snap = str(step.get("before_snapshot") or "")
        a_snap = str(step.get("after_snapshot") or "")
        if a_snap and a_snap != b_snap:
            b_lines = {ln.strip().lower() for ln in b_snap.splitlines() if ln.strip()}
            added = "\n".join(
                ln.strip().lower()
                for ln in a_snap.splitlines()
                if ln.strip() and ln.strip().lower() not in b_lines
            )
            if added:
                post_delta_blobs.append(added)
        a_rend = str(step.get("after_rendered") or "").lower()
        b_rend = str(step.get("before_rendered") or "").lower()
        if a_rend and a_rend != b_rend:
            post_delta_blobs.append(a_rend)

    if requires_create and submit_or_button_clicks == 0 and url_or_dialog_transitions == 0:
        reasons.append(
            "workflow requires creating a record, but zero non-filter button/submit/navigation actions were executed"
        )
    if requires_checkout_or_submit and submit_or_button_clicks == 0 and url_or_dialog_transitions == 0:
        reasons.append(
            "workflow requires submission/checkout/confirmation, but zero submit/confirm/navigation actions were executed"
        )
    if requires_update_or_delete and non_filter_mutating_actions == 0:
        reasons.append(
            "workflow requires updating/deleting state, but zero non-filter mutating actions were executed"
        )

    # 2. Clause + Quoted-Literal coverage check (universal, zero hardcoded verb list)
    clauses = extract_goal_clauses(wf)
    action_clauses = [c for c in clauses if not c["is_verify"]]
    all_action_text = "\n".join(action_blobs)
    all_delta_text = "\n".join(post_delta_blobs)
    final_obs_text = f"{(final_snapshot or '').lower()}\n{(final_url or '').lower()}"

    # 2a. Every explicit quoted literal in an action clause must appear in executed action evidence or post-action DOM/URL delta
    seen_lits: set[str] = set()
    for c in action_clauses:
        for lit in c["quoted_literals"]:
            low = lit.lower()
            if low in seen_lits:
                continue
            seen_lits.add(low)
            if low not in all_action_text and low not in all_delta_text:
                reasons.append(
                    f"uncovered goal literal {lit!r} (from clause {c['clause']!r}) was never entered, selected, clicked, or observed in post-action deltas"
                )

    # 2b. For multi-clause goals (>= 2 action clauses), every action clause with distinctive tokens must have backing action evidence
    satisfied_by_clause = {
        m.clause.strip().lower(): (m.evidence or "")
        for m in (milestones or [])
        if m.status == "satisfied"
    }
    combined_evidence_text = f"{all_action_text}\n{all_delta_text}"
    if len(action_clauses) >= 2 and actions:
        for c in action_clauses:
            if c["quoted_literals"]:
                continue
            ev = satisfied_by_clause.get(c["clause"].strip().lower(), "")
            if ev and any(
                k in ev.lower()
                for k in ("checked", "toggled", "deleted", "reduced controls", "handled native dialog", "typed", "submitted", "hover")
            ):
                continue
            tokens = c["distinctive_tokens"]
            if not tokens:
                continue
            if not any((tok[:5] if len(tok) >= 6 else tok) in combined_evidence_text for tok in tokens):
                reasons.append(
                    f"uncovered goal clause {c['clause']!r} (no executed action matched {tokens[:3]})"
                )

    # 2c. Quoted literals in pure-verification clauses (positive checks) should appear in action/delta/final observation
    for c in clauses:
        if not c["is_verify"]:
            continue
        low_clause = c["clause"].lower()
        # Skip absence/negative checks like "verify 'X' is not shown"
        if re.search(r"\b(?:is\s+not|are\s+not|no\s+longer|not\s+(?:shown|visible|present|listed))\b", low_clause):
            continue
        for lit in c["quoted_literals"]:
            low = lit.lower()
            if low in seen_lits:
                continue
            seen_lits.add(low)
            if (
                low not in all_action_text
                and low not in all_delta_text
                and (final_obs_text.strip() and low not in final_obs_text)
            ):
                reasons.append(
                    f"verification literal {lit!r} (from {c['clause']!r}) was not observed in post-action state"
                )

    return reasons


_MILESTONE_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "then", "open",
    "page", "verify", "check", "click", "button", "link", "named", "called",
    "item", "items", "todo", "todos", "product", "products", "list", "state",
})


def _classify_milestone_kind(clause: str) -> Literal[
    "input", "toggle", "filter", "hover", "delete", "navigate", "add_cart", "submit", "generic"
]:
    low = clause.lower().strip()
    if re.search(r"\b(?:delete|remove)\b", low):
        return "delete"
    if re.search(r"\b(?:hover|reveal)\b", low):
        return "hover"
    # Terminal submission / checkout / order confirmation intent takes precedence over checkbox toggle
    if re.search(
        r"\b(?:checkout|submit|log\s*in|sign\s*in|save|place\s+order|confirm\s+order|complete\s+(?:the\s+)?(?:checkout|order|purchase|form))\b",
        low,
    ):
        return "submit"
    # Explicit typing into a filter/search box (e.g. "Type pixel into the task filter input")
    # must classify as "input" rather than click-only "filter"
    if re.match(r"^\s*(?:type|enter|fill)\b", low):
        return "input"
    if re.search(r"\b(?:filter|sort)\b", low):
        return "filter"
    if re.search(r"\b(?:mark|complete|completed|toggle|uncheck|check\s+(?:the\s+)?(?:box|checkbox))\b", low):
        return "toggle"
    if re.search(r"\b(?:add\b.*\bcart|add\s+to\s+cart|select\s+and\s+add)\b", low):
        return "add_cart"
    if re.search(r"\b(?:create|type|enter|fill|search)\b", low):
        return "input"
    if re.search(r"\b(?:navigate|proceed|open|view)\b", low):
        return "navigate"
    return "generic"


def _extract_expected_tokens(clause: str) -> list[str]:
    quoted = [q.strip().lower() for q in re.findall(r"""["']([^"'\n]{2,80})["']""", clause) if q.strip()]
    words = [
        w.lower()
        for w in re.findall(r"[a-zA-Z0-9]{3,}", clause)
        if w.lower() not in _MILESTONE_STOPWORDS
    ]
    return list(dict.fromkeys(quoted + words))[:10]


def decompose_workflow_milestones(workflow: str) -> list[MilestoneState]:
    """Decompose a workflow description into ordered sequential MilestoneState items without a hardcoded verb gate."""
    if not workflow or not workflow.strip():
        return []
    milestones: list[MilestoneState] = []
    for entry in extract_goal_clauses(workflow):
        if entry["is_verify"]:
            continue
        clause = entry["clause"]
        milestones.append(
            MilestoneState(
                id=f"M{len(milestones) + 1}",
                clause=clause,
                kind=_classify_milestone_kind(clause),
                expected_tokens=_extract_expected_tokens(clause),
                status="pending",
                evidence="",
            )
        )
    return milestones


class MilestoneTracker:
    """Evidence-backed milestone state machine; marks milestones satisfied ONLY from observed execution deltas."""

    def __init__(self, milestones: list[MilestoneState]) -> None:
        self.milestones: list[MilestoneState] = list(milestones)

    @classmethod
    def from_workflow(cls, workflow: str) -> MilestoneTracker:
        return cls(decompose_workflow_milestones(workflow))

    def pending_milestones(self) -> list[MilestoneState]:
        return [m for m in self.milestones if m.status == "pending"]

    def to_prompt_payload(self) -> list[dict[str, Any]]:
        return [
            {
                "id": m.id,
                "clause": m.clause,
                "status": m.status,
                **({"evidence": m.evidence} if m.evidence else {}),
            }
            for m in self.milestones
        ]

    @staticmethod
    def _evidence_for_milestone(
        m: MilestoneState,
        *,
        action: str,
        target: dict[str, Any],
        before_url: str,
        after_url: str,
        before_snapshot: str,
        after_snapshot: str,
        before_controls: list[dict[str, Any]],
        after_controls: list[dict[str, Any]],
        before_fp: StateFingerprint,
        after_fp: StateFingerprint,
        input_text: str = "",
        dialog_events: Optional[list[dict[str, Any]]] = None,
        before_input_values: Optional[dict[str, str]] = None,
        after_input_values: Optional[dict[str, str]] = None,
        after_validation_messages: Optional[dict[str, str]] = None,
        transient_events: Optional[list[dict[str, Any]]] = None,
    ) -> str:
        from agents.explorer_v2.perception import diff_control_states

        fp_changed = after_fp != before_fp
        url_changed = (
            ToolGuards.normalize_url(after_url) != ToolGuards.normalize_url(before_url)
            or after_url != before_url
        )
        tgt_role = str(target.get("role") or "").strip().lower()
        tgt_name = str(target.get("name") or "").strip().lower()
        tgt_anchor = str(target.get("container_anchor_text") or "").strip().lower()
        after_snap_low = (after_snapshot or "").lower()
        before_snap_low = (before_snapshot or "").lower()
        after_url_low = (after_url or "").lower()
        quoted_tokens = [
            q.strip().lower() for q in re.findall(r"""["']([^"'\n]{2,80})["']""", m.clause) if q.strip()
        ]
        dlg_text = " ".join(str(d.get("message") or "") for d in (dialog_events or [])).strip()
        dlg_low = dlg_text.lower()
        toast_text = " ".join(str(t.get("text") or "") for t in (transient_events or [])).strip()
        toast_low = toast_text.lower()
        after_vals_low = " ".join(str(v) for v in (after_input_values or {}).values()).lower()
        input_delta_hit = bool(
            before_input_values is not None
            and after_input_values is not None
            and any(before_input_values.get(k, "") != v for k, v in after_input_values.items())
        )
        token_hit = any(
            t in tgt_name
            or t in tgt_anchor
            or t in after_url_low
            or (dlg_low and t in dlg_low)
            or (toast_low and t in toast_low)
            or (after_vals_low and t in after_vals_low)
            for t in m.expected_tokens
        )

        # Native browser dialog evidence satisfies dialog/submit/create/generic milestones
        if dialog_events:
            if m.kind in ("submit", "generic", "input") and (
                token_hit
                or any(
                    kw in m.clause.lower()
                    for kw in (
                        "dialog",
                        "alert",
                        "confirm",
                        "accept",
                        "dismiss",
                        "customer",
                        "account",
                        "create",
                        "add",
                        "submit",
                    )
                )
            ):
                return f"handled native dialog ({dialog_events[0].get('dialog_type', 'alert')}): {dlg_text[:100]!r}"

        if m.kind == "input":
            if action not in ("type", "fill_form"):
                return ""
            # A "create ..." milestone cannot be satisfied merely by typing into a filter/search box
            if (
                _CREATE_ONLY_CLAUSE_RE.search(m.clause)
                and not _TYPE_FILTER_CLAUSE_RE.search(m.clause)
                and _FILTER_SEARCH_TARGET_RE.search(tgt_name)
            ):
                return ""
            in_low = (input_text or "").strip().lower()
            if in_low and (
                in_low in after_snap_low or in_low in after_url_low or in_low in after_vals_low
            ):
                return f"typed payload {input_text!r} observed in post-action state"
            if quoted_tokens and any(
                qt in after_snap_low or qt in after_url_low or qt in after_vals_low
                for qt in quoted_tokens
            ):
                return "typed expected value observed in post-action state"
            if input_delta_hit:
                return f"live input value updated for {target.get('name', 'input')!r}"
            if fp_changed:
                return f"type into {target.get('name', 'input')!r} changed page fingerprint"
            return ""

        if m.kind == "toggle":
            wants_uncheck = bool(re.search(r"\b(?:uncheck|deselect|turn\s+off|disable)\b", m.clause, re.I))
            wants_check = (not wants_uncheck) and bool(
                re.search(r"\b(?:check|mark|complete|completed|select|enable)\b", m.clause, re.I)
            )
            diffs = diff_control_states(before_controls, after_controls)
            checked_diffs = [d for d in diffs if d.get("attribute") == "checked"]
            for d in checked_diffs:
                before_val = d.get("before")
                after_val = d.get("after")
                if wants_uncheck and not (before_val is True and after_val is False):
                    continue
                if wants_check and not (before_val is False and after_val is True):
                    continue
                return f"{d['role']} {d['name']!r} checked {before_val} -> {after_val}"
            pressed_diffs = [d for d in diffs if d.get("attribute") == "pressed"]
            if not checked_diffs and pressed_diffs:
                pd = pressed_diffs[0]
                return f"{pd['role']} {pd['name']!r} pressed {pd.get('before')} -> {pd.get('after')}"
            if (
                not checked_diffs
                and action == "click"
                and tgt_role in ("button", "menuitem", "tab")
                and fp_changed
                and token_hit
            ):
                return f"clicked action {tgt_role} {target.get('name', '')!r} with state transition"
            if checked_diffs or wants_check or wants_uncheck:
                return ""
            if action == "click" and tgt_role in ("checkbox", "radio", "switch") and (
                fp_changed or input_delta_hit
            ):
                return f"toggled {tgt_role} {target.get('name', '')!r} with state transition"
            # Support clipped React checkboxes activated via visible wrapper/label
            if (
                action == "click"
                and tgt_role in ("generic", "label")
                and (input_delta_hit or (fp_changed and token_hit))
            ):
                return f"toggled via visible wrapper {target.get('name', '')!r} with state transition"
            return ""

        if m.kind == "filter":
            if action not in ("click", "select", "type", "press_key"):
                return ""
            if action == "type":
                in_low = (input_text or "").strip().lower()
                if (
                    (in_low and (in_low in after_snap_low or in_low in after_vals_low))
                    or input_delta_hit
                    or fp_changed
                ):
                    return f"filtered via live input {target.get('name', 'input')!r} ({input_text!r})"
                return ""
            state_shifted = (
                url_changed
                or after_fp.container_state_hash != before_fp.container_state_hash
                or after_fp.ax_structure_hash != before_fp.ax_structure_hash
                or after_fp.control_states_hash != before_fp.control_states_hash
                or input_delta_hit
            )
            if state_shifted and (
                token_hit
                or input_delta_hit
                or tgt_role
                in ("link", "tab", "button", "combobox", "listbox", "option", "checkbox", "radio", "switch", "slider", "spinbutton", "generic", "label")
            ):
                return f"filter/view transition via {target.get('name', action)!r} ({after_url})"
            return ""

        if m.kind == "hover":
            if action != "hover":
                return ""
            before_names = {(c.get("role"), c.get("name")) for c in before_controls}
            new_ctrls = [
                c.get("name")
                for c in after_controls
                if (c.get("role"), c.get("name")) not in before_names
            ]
            if new_ctrls:
                return f"hover revealed control(s): {', '.join(str(n) for n in new_ctrls[:3])}"
            if fp_changed:
                return f"hover on {target.get('name', '')!r} changed page fingerprint"
            return ""

        if m.kind == "delete":
            if action != "click":
                return ""
            removed_payload = any(
                qt in before_snap_low and qt not in after_snap_low for qt in quoted_tokens
            )
            if removed_payload:
                return "deleted target payload removed from post-action snapshot"
            if len(after_controls) < len(before_controls) and (
                re.search(r"\b(?:delete|remove|clear|trash)\b", tgt_name) or token_hit
            ):
                return f"click {target.get('name', '')!r} reduced controls {len(before_controls)} -> {len(after_controls)}"
            if fp_changed and re.search(r"\b(?:delete|remove|clear|trash)\b", tgt_name):
                return f"click {target.get('name', '')!r} transitioned page fingerprint"
            return ""

        if m.kind == "add_cart":
            if action != "click":
                return ""
            state_updated = (
                after_fp.modal_state_hash != before_fp.modal_state_hash
                or after_fp.container_state_hash != before_fp.container_state_hash
                or after_fp.control_states_hash != before_fp.control_states_hash
                or after_fp.ax_structure_hash != before_fp.ax_structure_hash
                or url_changed
            )
            if state_updated and (token_hit or "cart" in tgt_name or "add" in tgt_name):
                return f"cart/item state updated after clicking {target.get('name', '')!r}"
            return ""

        if m.kind == "navigate":
            if action != "click" and not (action == "select" and tgt_role in ("combobox", "listbox")):
                return ""
            aria_state_shifted = (
                tgt_role in ("tab", "combobox", "listbox", "option")
                and after_fp.control_states_hash != before_fp.control_states_hash
            )
            # When the navigate clause names an explicit quoted target (e.g. 'Tab X'), require matching it rather than any unrelated URL change
            if quoted_tokens:
                if (url_changed or after_fp.ax_structure_hash != before_fp.ax_structure_hash or aria_state_shifted) and token_hit:
                    return f"navigated to {after_url} via {target.get('name', '')!r}"
                return ""
            if (url_changed or after_fp.ax_structure_hash != before_fp.ax_structure_hash or aria_state_shifted) and (
                token_hit or url_changed
            ):
                return f"navigated to {after_url} via {target.get('name', '')!r}"
            return ""

        if m.kind == "submit":
            if action not in ("click", "type"):
                return ""
            # Fail-closed guard on inline/HTML5 validation errors MUST run before token_hit
            if after_validation_messages and not url_changed:
                return ""
            if (url_changed or fp_changed) and (token_hit or url_changed):
                return f"submitted via {target.get('name', action)!r} -> {after_url}"
            if fp_changed and not after_validation_messages:
                is_submit_ctrl = (
                    (tgt_role == "button" or action == "type")
                    and bool(
                        re.search(
                            r"\b(?:register|submit|save|create|sign\s*up|confirm|continue|apply|send|place\s+order|complete|log\s*in|sign\s*in)\b",
                            tgt_name,
                            re.I,
                        )
                    )
                )
                if is_submit_ctrl:
                    m_bt = re.search(r"-\s*Page Title:\s*(.+)", before_snapshot or "")
                    m_at = re.search(r"-\s*Page Title:\s*(.+)", after_snapshot or "")
                    title_changed = bool(
                        m_bt and m_at and m_bt.group(1).strip() != m_at.group(1).strip()
                    )
                    b_tb = sum(
                        1
                        for c in before_controls
                        if str(c.get("role") or "").lower() in ("textbox", "searchbox", "spinbutton")
                    ) or len(re.findall(r"-\s+(?:textbox|searchbox|spinbutton)\b", before_snap_low))
                    a_tb = sum(
                        1
                        for c in after_controls
                        if str(c.get("role") or "").lower() in ("textbox", "searchbox", "spinbutton")
                    ) or len(re.findall(r"-\s+(?:textbox|searchbox|spinbutton)\b", after_snap_low))
                    form_cleared = b_tb > 0 and a_tb < b_tb
                    b_lines = {
                        _VOLATILE_AX_ATTR_RE.sub("", ln).strip().lower()
                        for ln in (before_snapshot or "").splitlines()
                        if ln.strip()
                    }
                    new_lines_text = "\n".join(
                        _VOLATILE_AX_ATTR_RE.sub("", ln).strip()
                        for ln in (after_snapshot or "").splitlines()
                        if ln.strip()
                        and _VOLATILE_AX_ATTR_RE.sub("", ln).strip().lower() not in b_lines
                    )
                    _confirm_re = r"\b(?:created|success(?:ful(?:ly)?)?|welcome|confirmed|thanks|thank\s+you|submitted|saved|complete(?:d)?)\b"
                    new_confirm = bool(
                        re.search(_confirm_re, new_lines_text, re.I)
                        or (toast_text and re.search(_confirm_re, toast_text, re.I))
                    )
                    modal_closed = bool(before_fp.modal_state_hash and after_fp.modal_state_hash != before_fp.modal_state_hash)
                    values_cleared = bool(
                        before_input_values
                        and any(str(v).strip() for v in before_input_values.values())
                        and after_input_values is not None
                        and not any(str(v).strip() for v in after_input_values.values())
                    )
                    if title_changed or form_cleared or modal_closed or values_cleared or new_confirm:
                        return f"same-URL postback completed via {target.get('name', action)!r} -> {after_url}"
            return ""

        # Generic milestone (also supports async content arriving after a wait)
        if action == "wait":
            if fp_changed and (
                token_hit
                or len(m.expected_tokens) == 0
                or any(t in after_snap_low and t not in before_snap_low for t in m.expected_tokens)
            ):
                return f"async page state settled after wait at {after_url}"
            return ""

        if (
            toast_text
            and not after_validation_messages
            and toast_low not in before_snap_low
            and (token_hit or fp_changed)
            and not re.search(r"\b(?:error|failed|invalid|required)\b", toast_low)
        ):
            return f"transient confirmation toast observed: {toast_text[:100]!r}"

        select_token_hit = bool(
            action == "select"
            and input_text
            and any(t in input_text.strip().lower() for t in m.expected_tokens)
        )
        # Typing into a search/filter box cannot satisfy a mutating generic milestone (e.g. update/edit/save)
        if (
            action == "type"
            and _FILTER_SEARCH_TARGET_RE.search(tgt_name)
            and _MUTATING_GOAL_CLAUSE_RE.search(m.clause)
            and not _FILTER_SEARCH_TARGET_RE.search(m.clause)
        ):
            return ""
        # When a generic clause specifies explicit quoted literals (e.g. "deposit '500'" or "transfer '200'"),
        # require an explicit match in input_text, target, URL, or post-action DOM delta rather than any unrelated input change.
        if quoted_tokens:
            in_low = (input_text or "").strip().lower()
            quoted_hit = any(
                qt in in_low
                or qt in tgt_name
                or qt in tgt_anchor
                or qt in after_url_low
                or (qt in after_snap_low and qt not in before_snap_low)
                or (qt in after_vals_low)
                for qt in quoted_tokens
            )
            if (fp_changed or input_delta_hit) and quoted_hit:
                return f"{action} on {target.get('name', '')!r} matched expected literal"
            return ""
        if (fp_changed or input_delta_hit) and (
            token_hit or select_token_hit or len(m.expected_tokens) == 0 or url_changed or input_delta_hit
        ):
            return f"{action} on {target.get('name', '')!r} changed page state"
        return ""

    def evaluate_post_action(
        self,
        *,
        action: str,
        target: dict[str, Any],
        before_url: str,
        after_url: str,
        before_snapshot: str,
        after_snapshot: str,
        before_controls: list[dict[str, Any]],
        after_controls: list[dict[str, Any]],
        before_fp: StateFingerprint,
        after_fp: StateFingerprint,
        input_text: str = "",
        dialog_events: Optional[list[dict[str, Any]]] = None,
        before_input_values: Optional[dict[str, str]] = None,
        after_input_values: Optional[dict[str, str]] = None,
        after_validation_messages: Optional[dict[str, str]] = None,
        transient_events: Optional[list[dict[str, Any]]] = None,
        max_matches: int = 8,
    ) -> list[str]:
        """Evaluate pending milestones against observed post-action evidence; returns newly satisfied IDs."""
        newly_satisfied: list[str] = []
        checked = 0
        toggle_satisfied_count = 0
        for m in self.milestones:
            if m.status != "pending":
                continue
            if m.kind == "toggle" and toggle_satisfied_count >= 1:
                break
            ev = self._evidence_for_milestone(
                m,
                action=action,
                target=target,
                before_url=before_url,
                after_url=after_url,
                before_snapshot=before_snapshot,
                after_snapshot=after_snapshot,
                before_controls=before_controls,
                after_controls=after_controls,
                before_fp=before_fp,
                after_fp=after_fp,
                input_text=input_text,
                dialog_events=dialog_events,
                before_input_values=before_input_values,
                after_input_values=after_input_values,
                after_validation_messages=after_validation_messages,
                transient_events=transient_events,
            )
            if ev:
                m.status = "satisfied"
                m.evidence = ev
                newly_satisfied.append(m.id)
                checked += 1
                if m.kind == "toggle":
                    toggle_satisfied_count += 1
                if checked >= max_matches:
                    break
            else:
                # Preserve milestone ordering: stop at first unsatisfied milestone
                break
        return newly_satisfied


@dataclass(frozen=True)
class StateFingerprint:
    """State-aware page fingerprint distinguishing genuine DOM/modal/control/input/portal transitions from stalls."""

    url: str
    ax_structure_hash: str
    control_states_hash: str
    modal_state_hash: str
    container_state_hash: str
    digest: str
    input_values_hash: str = ""
    portal_state_hash: str = ""


def _short_sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:16]


def compute_state_fingerprint(
    url: str,
    snapshot: str,
    controls: Optional[list[dict[str, Any]]] = None,
    *,
    input_values: Optional[dict[str, str]] = None,
    control_states: Optional[list[dict[str, Any]]] = None,
    portal_containers: Optional[list[dict[str, Any]]] = None,
) -> StateFingerprint:
    """Compute a deterministic state-aware fingerprint from URL, AX structure, control states, modals, containers, live inputs, and open overlays/portals."""
    from agents.flow_explorer import AXTreeParser

    norm_url = ToolGuards.normalize_url(url)

    # 1. Relevant AX-tree structure hash (strip volatile refs/geometry/headers)
    norm_lines: list[str] = []
    for raw_ln in (snapshot or "").splitlines():
        cleaned = _VOLATILE_AX_ATTR_RE.sub("", raw_ln).rstrip()
        stripped = cleaned.strip()
        if not stripped or stripped.startswith(("### ", "```", "Page URL:", "- Page ")):
            continue
        norm_lines.append(cleaned)
    ax_structure_hash = _short_sha256("\n".join(norm_lines))

    # 2. Interactive control states (counts + checked/disabled/expanded/selected)
    def _tri(v: Any) -> int:
        return -1 if v is None else int(bool(v))

    ctrl_list = controls or []
    ctrl_tuples = sorted(
        (
            str(c.get("role") or ""),
            str(c.get("name") or ""),
            _tri(c.get("checked")),
            bool(c.get("disabled", False)),
            _tri(c.get("expanded")),
            _tri(c.get("selected")),
            str(c.get("container_anchor_text") or ""),
        )
        for c in ctrl_list
    )
    control_states_hash = _short_sha256(
        json.dumps({"count": len(ctrl_tuples), "controls": ctrl_tuples}, sort_keys=True, default=str)
    )

    # 3 & 4. Open modal/dialog state + result/cart/collection container state transitions
    parser = AXTreeParser()
    roots = parser.parse(snapshot or "")
    modal_entries: list[str] = []
    container_entries: list[str] = []

    def _collect_text(node: Any, limit: int = 8) -> list[str]:
        out: list[str] = []
        txt = (getattr(node, "effective_name", None) or getattr(node, "name", "") or "").strip()
        if txt:
            out.append(txt[:80])
        for ch in getattr(node, "children", []) or []:
            if len(out) >= limit:
                break
            out.extend(_collect_text(ch, limit - len(out)))
        return out[:limit]

    def _walk(node: Any) -> None:
        r = (getattr(node, "role", "") or "").strip().lower()
        if r in _MODAL_ROLES:
            modal_entries.append(f"{r}:{'|'.join(_collect_text(node, 10))}")
        if r in _CONTAINER_ROLES:
            n_children = len(getattr(node, "children", []) or [])
            container_entries.append(f"{r}[{n_children}]:{'|'.join(_collect_text(node, 4))}")
        for ch in getattr(node, "children", []) or []:
            _walk(ch)

    for root in roots:
        _walk(root)

    modal_state_hash = _short_sha256("\n".join(sorted(modal_entries)))
    container_state_hash = _short_sha256("\n".join(container_entries))

    # 5. Live DOM input values hash (captures controlled/masked inputs not echoed into AX lines)
    input_values_hash = ""
    if input_values:
        input_values_hash = _short_sha256(json.dumps(input_values, sort_keys=True, default=str))

    # 6. Open overlay/portal + ARIA selection state hash (captures custom popover/listbox/menu interactions)
    portal_state_hash = ""
    portal_payload: dict[str, Any] = {}
    if portal_containers:
        portal_payload["portals"] = sorted(
            (
                str(p.get("role") or ""),
                str(p.get("name") or ""),
                int(p.get("item_count") or 0),
                tuple(str(x) for x in (p.get("sample_items") or [])[:8]),
            )
            for p in portal_containers
            if isinstance(p, dict)
        )
    if control_states:
        aria_states = sorted(
            (
                str(cs.get("role") or ""),
                str(cs.get("accessible_name") or cs.get("key") or ""),
                str(cs.get("aria_checked") or ""),
                str(cs.get("aria_selected") or ""),
                str(cs.get("aria_expanded") or ""),
                str(cs.get("aria_pressed") or ""),
                str(cs.get("portal_role") or ""),
            )
            for cs in control_states
            if isinstance(cs, dict)
            and any(
                cs.get(k)
                for k in ("aria_checked", "aria_selected", "aria_expanded", "aria_pressed", "portal_role")
            )
        )
        if aria_states:
            portal_payload["aria_states"] = aria_states
    if portal_payload:
        portal_state_hash = _short_sha256(json.dumps(portal_payload, sort_keys=True, default=str))

    digest_payload = (
        f"{norm_url}|{ax_structure_hash}|{control_states_hash}|{modal_state_hash}|{container_state_hash}"
    )
    if input_values_hash:
        digest_payload = f"{digest_payload}|{input_values_hash}"
    if portal_state_hash:
        digest_payload = f"{digest_payload}|{portal_state_hash}"
    digest = _short_sha256(digest_payload)

    return StateFingerprint(
        url=norm_url,
        ax_structure_hash=ax_structure_hash,
        control_states_hash=control_states_hash,
        modal_state_hash=modal_state_hash,
        container_state_hash=container_state_hash,
        digest=digest,
        input_values_hash=input_values_hash,
        portal_state_hash=portal_state_hash,
    )


class FormFieldEntry(BaseModel):
    """Grounded single field entry for batched fill_form execution."""

    model_config = ConfigDict(extra="forbid", strict=True)
    target_id: int
    value: str


class PageUnderstanding(BaseModel):
    """Structured 1-line summary and visible facts observed on the current settled page."""

    page_kind: str = ""
    key_visible_facts: list[str] = Field(default_factory=list)


class GoalChecklistItem(BaseModel):
    """Explicit working-memory checklist item tracked across turns with structured proof pointers."""

    requirement: str
    status: Literal["done", "pending"] = "pending"
    action_steps: list[int] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    note: str = ""
    evidence_quotes: list[str] = Field(default_factory=list)


class LastActionOutcome(BaseModel):
    """Comparison of previous expected_effect against actual settled DOM/URL delta."""

    status: Literal["none", "succeeded", "no_effect", "failed"] = "none"
    detail: str = ""


class NextActionSpec(BaseModel):
    """Next browser action proposed by the Working-Memory Brain."""

    type: Literal[
        "click",
        "hover",
        "type",
        "select",
        "fill_form",
        "handle_dialog",
        "press_key",
        "scroll",
        "wait",
        "search_snapshot",
        "navigate_back",
        "reload",
        "gap",
    ]
    ref: Optional[str] = None
    target_id: Optional[int] = None
    value: Optional[str] = None
    fields: Optional[list[FormFieldEntry]] = None
    key: Optional[str] = None
    scroll_direction: Optional[Literal["down", "up"]] = None
    submit: bool = False
    dialog_accept: Optional[bool] = None
    prompt_text: Optional[str] = None
    expected_effect: str = ""


class WorkingMemoryDecision(BaseModel):
    """Strict turn-by-turn working-memory brain output schema."""

    page_understanding: PageUnderstanding
    goal_checklist: list[GoalChecklistItem] = Field(default_factory=list)
    last_action_outcome: LastActionOutcome = Field(default_factory=LastActionOutcome)
    all_requirements_met: bool = False
    next_action: Optional[NextActionSpec] = None


def ground_checklist_evidence(
    checklist: list[GoalChecklistItem],
    *,
    snapshot: str = "",
    rendered_text: str = "",
    current_url: str = "",
    executed_actions: Optional[list[dict[str, Any]]] = None,
    rendered_refs: Optional[set[str]] = None,
    seen_refs: Optional[set[str]] = None,
) -> list[str]:
    """Deterministic ID-based grounding for WorkingMemoryDecision.goal_checklist.

    Verifies:
    - `action_steps`: every cited 1-based step index exists in Playwright's recorded successful `executed_actions`.
    - `evidence_refs`: every cited element ref ID exists in the current turn's rendered ref map OR in `seen_refs`
      (cumulative session ref history rendered to the LLM on earlier turns).
    - Fails closed on fabricated/non-existent ref IDs, non-existent/failed action_steps, pending items, or zero proof.
    - Legacy `evidence_quotes` (without IDs) on a turn with executed Playwright actions are resolved permissively
      instead of aborting over formatting/bracket differences.

    Returns list of ungrounded requirement descriptions (empty list == grounded).
    """
    if not checklist:
        return ["goal_checklist is empty; list each goal requirement with action_steps or evidence_refs before finishing"]

    actions_list = [a for a in (executed_actions or []) if isinstance(a, dict)]
    valid_steps: set[int] = set()
    for idx_1, act in enumerate(actions_list, start=1):
        if act.get("failed") is True or act.get("success") is False:
            continue
        valid_steps.add(idx_1)

    if rendered_refs is not None:
        valid_refs = {str(r).strip() for r in rendered_refs if str(r).strip()}
    else:
        valid_refs = {m.strip() for m in re.findall(r"\[ref=([^\]]+)\]", snapshot or "") if m.strip()}
    if seen_refs:
        valid_refs |= {str(r).strip() for r in seen_refs if str(r).strip()}

    fallback_blob = re.sub(r"\s+", " ", f"{snapshot or ''} {rendered_text or ''} {current_url or ''}").strip().lower()

    ungrounded: list[str] = []
    for item in checklist:
        if item.status != "done":
            ungrounded.append(f"Requirement still pending: {item.requirement}")
            continue

        steps = [int(s) for s in (item.action_steps or [])]
        refs = [
            re.sub(r"^\[?ref=([^\]\s]+)\]?$", r"\1", r.strip())
            for r in (item.evidence_refs or [])
            if isinstance(r, str) and r.strip()
        ]
        legacy_quotes = [q.strip() for q in (item.evidence_quotes or []) if isinstance(q, str) and q.strip()]

        bad_steps = [s for s in steps if s not in valid_steps]
        if bad_steps:
            ungrounded.append(
                f"Invalid action_steps {bad_steps!r} for '{item.requirement}' (recorded successful steps: 1..{len(actions_list)})"
            )
            continue

        bad_refs = [r for r in refs if r not in valid_refs]
        if bad_refs:
            ungrounded.append(
                f"Fabricated/missing evidence_refs {bad_refs!r} for '{item.requirement}' not in rendered ref history"
            )
            continue

        if steps or refs:
            continue

        if legacy_quotes:
            if valid_steps:
                # Permissive fallback when Playwright actions actually succeeded and LLM used legacy free-text quotes
                continue
            missing_q = [q for q in legacy_quotes if re.sub(r"\s+", " ", q).strip().lower() not in fallback_blob]
            if not missing_q:
                continue
            ungrounded.append(
                f"Legacy evidence_quotes {missing_q!r} for '{item.requirement}' not found and no action_steps/evidence_refs cited"
            )
            continue

        ungrounded.append(
            f"Missing structured proof (action_steps or evidence_refs) for: {item.requirement}"
        )
    return ungrounded


class ExplorerV2Decision(BaseModel):
    """Structured turn decision combining Browser-Use evidence state and Magentic-One ledger."""

    model_config = ConfigDict(extra="forbid", strict=True)
    evaluation_previous_goal: Literal["success", "failed", "unknown"] = "unknown"
    memory: str = ""
    goal_achieved: bool = False
    is_request_satisfied: bool = False
    is_progress_being_made: bool = True
    is_in_loop: bool = False
    action: Literal[
        "click",
        "hover",
        "type",
        "select",
        "fill_form",
        "handle_dialog",
        "press_key",
        "scroll",
        "wait",
        "search_snapshot",
        "navigate_back",
        "reload",
        "finish",
        "stop",
        "gap",
    ]
    target_id: Optional[int] = None
    text: Optional[str] = None
    option_value: Optional[str] = None
    fields: Optional[list[FormFieldEntry]] = None
    key: Optional[str] = None
    scroll_direction: Optional[Literal["down", "up"]] = None
    scroll_amount: Optional[int] = None
    search_query: Optional[str] = None
    wait_seconds: Optional[float] = None
    wait_text: Optional[str] = None
    wait_text_gone: Optional[str] = None
    dialog_accept: Optional[bool] = None
    prompt_text: Optional[str] = None
    submit: bool = False
    success: Optional[bool] = None
    reason: str = Field(min_length=1)


class ProgressLedger:
    """Tracks stall counts, state-aware fingerprints, bounded waits, and fail-closed observation status."""

    def __init__(
        self,
        *,
        max_consecutive_waits: int = 2,
        max_stalls: int = 3,
        reset_stalls_on_progress: bool = False,
        max_wait_seconds_unchanged: float = 20.0,
    ) -> None:
        self.n_stalls: int = 0
        self.max_stalls: int = max(2, int(max_stalls))
        self.reset_stalls_on_progress: bool = bool(reset_stalls_on_progress)
        self.max_wait_seconds_unchanged: float = max(5.0, float(max_wait_seconds_unchanged))
        self.terminal_status: Literal["completed", "max_steps", "timeout", "error"] = "completed"
        self.goal_achieved: bool = False
        self.gap_reason: str = ""
        self.planner_reason: str = ""
        self.last_memory: str = ""
        self.last_request_satisfied: bool = False
        self.last_fingerprint: Optional[StateFingerprint] = None
        self.consecutive_waits: int = 0
        self.max_consecutive_waits: int = max(1, int(max_consecutive_waits))
        self._unchanged_wait_seconds: float = 0.0
        self._cross_origin_blocks: int = 0

    def _decay_stalls_on_progress(self) -> None:
        if self.reset_stalls_on_progress:
            self.n_stalls = 0
        else:
            self.n_stalls = max(0, self.n_stalls - 1)

    def record_wait_outcome(
        self,
        before_fp: StateFingerprint,
        after_fp: StateFingerprint,
        *,
        wait_seconds: float = 0.0,
        async_busy: bool = False,
    ) -> Optional[str]:
        """Evaluate a wait action using state-aware fingerprints and bound consecutive unchanged waits."""
        self.last_fingerprint = after_fp
        if after_fp != before_fp:
            self.consecutive_waits = 0
            self._unchanged_wait_seconds = 0.0
            self._decay_stalls_on_progress()
            return None

        self.consecutive_waits += 1
        self._unchanged_wait_seconds += max(0.0, float(wait_seconds or 0.0))

        # When a real spinner or in-flight fetch/XHR is active, allow bounded async polling up to 20s
        if (
            async_busy
            and self._unchanged_wait_seconds < self.max_wait_seconds_unchanged
            and self.consecutive_waits < max(self.max_consecutive_waits, 6)
        ):
            return (
                "An async network request or loading indicator is still active; "
                "continue waiting (with wait_text or wait_seconds up to 5.0) until content finishes loading."
            )

        self.n_stalls += 1
        if self.consecutive_waits >= self.max_consecutive_waits or self.n_stalls >= self.max_stalls:
            self.gap_reason = (
                f"Bounded wait limit reached ({self.consecutive_waits} consecutive waits) "
                f"with unchanged page state fingerprint at '{after_fp.url}'."
            )
            return "TERMINATE_GAP"
        return (
            "Waiting produced no page state transition (state fingerprint unchanged); "
            "do not wait again—choose an interactive control, dismiss any modal/overlay, "
            "use navigate_back, or report gap."
        )

    def record_guard_rejection(self, guard: GuardDecision) -> str:
        """Update stall ledger on a pre-execution guard block; returns 'TERMINATE_GAP' or steering text."""
        if guard.code == "CROSS_ORIGIN_BLOCKED":
            self._cross_origin_blocks += 1
            if self._cross_origin_blocks >= 2:
                self.n_stalls = max(self.n_stalls, self.max_stalls)
                self.gap_reason = guard.message
                return "TERMINATE_GAP"
            return (
                f"{guard.message} Stay on the current origin—do not click external links. "
                "If all workflow milestones are already satisfied in the current state, call finish "
                "with goal_achieved=True; otherwise choose an in-origin control."
            )
        if guard.code in ("REPEAT_CYCLE_WARNING", "REPEAT_CYCLE_BLOCKED", "DISABLED_TARGET"):
            self.n_stalls += 1
        if guard.code == "REPEAT_CYCLE_BLOCKED" or self.n_stalls >= self.max_stalls:
            self.gap_reason = guard.message
            return "TERMINATE_GAP"
        if guard.code == "REPEAT_CYCLE_WARNING":
            return (
                "This action with the same target and value was already executed. "
                "Inspect the current snapshot and last_action_delta—if the goal is already achieved, "
                "call stop with goal_achieved=True; otherwise choose a different enabled control, "
                "press_key, or navigate_back."
            )
        return guard.message

    def record_tool_error(self, error_msg: str) -> str:
        """Record a recoverable MCP tool execution error; returns 'TERMINATE_GAP' or steering text."""
        self.n_stalls += 1
        if self.n_stalls >= self.max_stalls:
            self.gap_reason = error_msg
            return "TERMINATE_GAP"
        return (
            f"The previous browser action was blocked by a runtime error: {error_msg}. "
            "Do NOT repeat the exact same failing target—inspect the refreshed snapshot and error cause: "
            "try the visible label/wrapper control, scroll into view, dismiss an overlay with press_key (key='Escape'), "
            "choose another enabled control, navigate_back, or report gap."
        )

    def record_step_outcome(
        self,
        decision: ExplorerV2Decision,
        executed_action: str,
        state_delta_non_empty: bool,
        *,
        before_fp: Optional[StateFingerprint] = None,
        after_fp: Optional[StateFingerprint] = None,
    ) -> Optional[str]:
        """Update stall ledger after an action executes.
        Fresh `type` and `select` actions never increment `n_stalls` on an empty AX delta.
        When state fingerprints are provided, same-URL DOM/modal/control/container transitions count as progress.
        Returns 'TERMINATE_GAP' when stalled >= max_stalls, steering text when stalled >= 1, or None.
        """
        if decision.memory:
            self.last_memory = decision.memory
        self.last_request_satisfied = decision.is_request_satisfied
        if executed_action != "wait":
            self.consecutive_waits = 0
            self._unchanged_wait_seconds = 0.0
        if before_fp is not None and after_fp is not None:
            self.last_fingerprint = after_fp
            effective_changed = after_fp != before_fp
        else:
            effective_changed = state_delta_non_empty

        stalled = False
        if decision.is_in_loop:
            stalled = True
        elif executed_action not in ("type", "select", "fill_form", "handle_dialog"):
            if decision.evaluation_previous_goal == "failed":
                stalled = True
            elif not effective_changed and executed_action in ("click", "hover", "navigate_back", "reload"):
                stalled = True

        if stalled:
            self.n_stalls += 1
        elif effective_changed:
            self._decay_stalls_on_progress()

        if self.n_stalls >= self.max_stalls:
            self.gap_reason = (
                f"Exploration stalled with unchanged page state fingerprint at '{after_fp.url}'."
                if after_fp is not None
                else "Exploration stalled with no progress across multiple steps."
            )
            return "TERMINATE_GAP"
        if self.n_stalls >= 1 and stalled:
            return (
                "Previous step made no progress or appeared to loop; "
                "do not repeat it—choose a different enabled control, scroll, navigate_back, or report gap."
            )
        return None

    def mark_terminal(
        self,
        terminal_status: Literal["completed", "max_steps", "timeout", "error"],
        *,
        goal_achieved: Optional[bool] = None,
        reason: str = "",
        is_request_satisfied: Optional[bool] = None,
    ) -> None:
        """Record explicit terminal outcome."""
        self.terminal_status = terminal_status
        if goal_achieved is not None:
            self.goal_achieved = bool(goal_achieved)
        if reason:
            self.planner_reason = reason
            if terminal_status != "completed" or self.goal_achieved is False:
                self.gap_reason = self.gap_reason or reason
        if is_request_satisfied is not None:
            self.last_request_satisfied = is_request_satisfied

    def finalize_observation_status(
        self,
        outcome_tracker: OutcomeTracker,
        actions: list,
    ) -> tuple[Literal["observed", "read_only_observed", "baseline_only", "gap"], str]:
        """Fail-closed mapping from ledger state to workflow_observations status and gap reason."""
        unfulfilled = [
            o.outcome_id
            for o in outcome_tracker.outcomes
            if o.assertion_required and o.status == "pending"
        ]
        if self.n_stalls >= self.max_stalls:
            return "gap", self.gap_reason or "Exploration stalled repeatedly without progress."
        if self.terminal_status != "completed":
            return "gap", self.gap_reason or f"Exploration ended with terminal status '{self.terminal_status}'."
        if not self.goal_achieved:
            return "gap", self.gap_reason or self.planner_reason or "Explorer did not achieve workflow goal."
        if not self.last_request_satisfied:
            return "gap", self.gap_reason or "Workflow goal was not satisfied before exploration ended."
        if unfulfilled:
            return "gap", self.gap_reason or f"Requested outcome(s) remain unattempted: {', '.join(unfulfilled)}."
        if not actions:
            return "baseline_only", "No action sequence observed; initial state only"
        return "observed", ""