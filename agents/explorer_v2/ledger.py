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
_MILESTONE_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "then", "open",
    "page", "verify", "check", "click", "button", "link", "named", "called",
    "item", "items", "todo", "todos", "product", "products", "list", "state",
})


def _classify_milestone_kind(clause: str) -> Literal[
    "input", "toggle", "filter", "hover", "delete", "navigate", "add_cart", "submit", "generic"
]:
    low = clause.lower()
    if re.search(r"\b(?:delete|remove)\b", low):
        return "delete"
    if re.search(r"\b(?:hover|reveal)\b", low):
        return "hover"
    if re.search(r"\b(?:filter|sort)\b", low):
        return "filter"
    # Terminal submission / checkout / order confirmation intent takes precedence over checkbox toggle
    if re.search(r"\b(?:checkout|submit|log\s*in|sign\s*in|save|place\s+order|confirm\s+order|complete\s+(?:the\s+)?(?:checkout|order|purchase|form))\b", low):
        return "submit"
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
    """Decompose a workflow description generically into structured MilestoneState items."""
    if not workflow or not workflow.strip():
        return []
    placeholders: dict[str, str] = {}

    def _mask(match: re.Match[str]) -> str:
        key = f"__Q{len(placeholders)}__"
        placeholders[key] = match.group(0)
        return key

    masked = re.sub(r"""["'][^"'\n]+["']""", _mask, workflow)
    raw_clauses = re.split(r"\s*(?:->|→|;|,|\band\s+then\b|\bthen\b|\band\b)\s*", masked, flags=re.I)

    milestones: list[MilestoneState] = []
    for idx, raw in enumerate(raw_clauses):
        clause = raw.strip().rstrip(".")
        for k, v in placeholders.items():
            clause = clause.replace(k, v)
        if not clause or len(clause) < 3:
            continue
        if _MILESTONE_PURE_VERIFY_RE.match(clause):
            continue
        if idx == 0 and re.match(r"^\s*open\s+\S+(?:\s+\S+)?$", clause, re.I) and len(raw_clauses) > 1:
            continue
        if _MILESTONE_ACTION_VERB_RE.search(clause):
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
    ) -> str:
        from agents.explorer_v2.perception import diff_control_states

        fp_changed = after_fp != before_fp
        url_changed = ToolGuards.normalize_url(after_url) != ToolGuards.normalize_url(before_url) or after_url != before_url
        tgt_role = str(target.get("role") or "").strip().lower()
        tgt_name = str(target.get("name") or "").strip().lower()
        tgt_anchor = str(target.get("container_anchor_text") or "").strip().lower()
        after_snap_low = (after_snapshot or "").lower()
        before_snap_low = (before_snapshot or "").lower()
        after_url_low = (after_url or "").lower()
        quoted_tokens = [q.strip().lower() for q in re.findall(r"""["']([^"'\n]{2,80})["']""", m.clause) if q.strip()]
        dlg_text = " ".join(str(d.get("message") or "") for d in (dialog_events or [])).strip()
        dlg_low = dlg_text.lower()
        input_delta_hit = bool(
            before_input_values is not None
            and after_input_values is not None
            and any(before_input_values.get(k, "") != v for k, v in after_input_values.items())
        )
        token_hit = any(
            t in tgt_name or t in tgt_anchor or t in after_url_low or (dlg_low and t in dlg_low)
            for t in m.expected_tokens
        )

        # Native browser dialog evidence satisfies dialog/submit/create/generic milestones
        if dialog_events:
            if m.kind in ("submit", "generic", "input") and (
                token_hit
                or any(kw in m.clause.lower() for kw in ("dialog", "alert", "confirm", "accept", "dismiss", "customer", "account", "create", "add", "submit"))
            ):
                return f"handled native dialog ({dialog_events[0].get('dialog_type', 'alert')}): {dlg_text[:100]!r}"

        if m.kind == "input":
            if action != "type":
                return ""
            in_low = (input_text or "").strip().lower()
            if in_low and (in_low in after_snap_low or in_low in after_url_low):
                return f"typed payload {input_text!r} observed in post-action state"
            if quoted_tokens and any(qt in after_snap_low or qt in after_url_low for qt in quoted_tokens):
                return f"typed expected value observed in post-action state"
            if fp_changed:
                return f"type into {target.get('name', 'input')!r} changed page fingerprint"
            return ""

        if m.kind == "toggle":
            diffs = diff_control_states(before_controls, after_controls)
            for d in diffs:
                if d.get("attribute") == "checked":
                    return f"{d['role']} {d['name']!r} checked {d['before']} -> {d['after']}"
            if action == "click" and tgt_role in ("checkbox", "radio", "switch") and fp_changed:
                return f"toggled {tgt_role} {target.get('name', '')!r} with fingerprint transition"
            return ""

        if m.kind == "filter":
            if action not in ("click", "select"):
                return ""
            if (url_changed or after_fp.container_state_hash != before_fp.container_state_hash or after_fp.ax_structure_hash != before_fp.ax_structure_hash) and (
                token_hit or tgt_role in ("link", "tab", "button", "combobox")
            ):
                return f"filter/view transition via {target.get('name', action)!r} ({after_url})"
            return ""

        if m.kind == "hover":
            if action != "hover":
                return ""
            before_names = {(c.get("role"), c.get("name")) for c in before_controls}
            new_ctrls = [c.get("name") for c in after_controls if (c.get("role"), c.get("name")) not in before_names]
            if new_ctrls:
                return f"hover revealed control(s): {', '.join(str(n) for n in new_ctrls[:3])}"
            if fp_changed:
                return f"hover on {target.get('name', '')!r} changed page fingerprint"
            return ""

        if m.kind == "delete":
            if action != "click":
                return ""
            # Verify removal from DOM/controls or explicit delete/remove control shrinking state
            removed_payload = any(
                qt in before_snap_low and qt not in after_snap_low
                for qt in quoted_tokens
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
                or url_changed
            )
            if state_updated and (token_hit or "cart" in tgt_name or "add" in tgt_name):
                return f"cart/item state updated after clicking {target.get('name', '')!r}"
            return ""

        if m.kind == "navigate":
            if action != "click":
                return ""
            if (url_changed or after_fp.ax_structure_hash != before_fp.ax_structure_hash) and (
                token_hit or url_changed
            ):
                return f"navigated to {after_url} via {target.get('name', '')!r}"
            return ""

        if m.kind == "submit":
            if action not in ("click", "type"):
                return ""
            # Mandatory Fix 1: fail-closed guard on inline/HTML5 validation errors MUST run before token_hit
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
                        1 for c in before_controls if str(c.get("role") or "").lower() in ("textbox", "searchbox", "spinbutton")
                    ) or len(re.findall(r"-\s+(?:textbox|searchbox|spinbutton)\b", before_snap_low))
                    a_tb = sum(
                        1 for c in after_controls if str(c.get("role") or "").lower() in ("textbox", "searchbox", "spinbutton")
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
                        if ln.strip() and _VOLATILE_AX_ATTR_RE.sub("", ln).strip().lower() not in b_lines
                    )
                    new_confirm = bool(
                        re.search(
                            r"\b(?:created|success(?:ful(?:ly)?)?|welcome|confirmed|thank\s+you|submitted|saved|complete(?:d)?)\b",
                            new_lines_text,
                            re.I,
                        )
                    )
                    if title_changed or form_cleared or new_confirm:
                        return f"same-URL postback completed via {target.get('name', action)!r} -> {after_url}"
            return ""

        # generic milestone
        if (fp_changed or input_delta_hit) and (token_hit or len(m.expected_tokens) == 0 or url_changed or input_delta_hit):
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
    ) -> list[str]:
        """Evaluate pending milestones against observed post-action evidence; returns newly satisfied IDs."""
        newly_satisfied: list[str] = []
        # Evaluate the earliest pending milestone (and allow at most one adjacent follow-on if a single action satisfied both)
        checked = 0
        for m in self.milestones:
            if m.status != "pending":
                continue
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
            )
            if ev:
                m.status = "satisfied"
                m.evidence = ev
                newly_satisfied.append(m.id)
                checked += 1
                if checked >= 2:
                    break
            else:
                # Preserve milestone ordering: stop at first unsatisfied milestone
                break
        return newly_satisfied


@dataclass(frozen=True)
class StateFingerprint:
    """State-aware page fingerprint distinguishing genuine DOM/modal/control transitions from stalls."""

    url: str
    ax_structure_hash: str
    control_states_hash: str
    modal_state_hash: str
    container_state_hash: str
    digest: str


def _short_sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:16]


def compute_state_fingerprint(
    url: str,
    snapshot: str,
    controls: Optional[list[dict[str, Any]]] = None,
) -> StateFingerprint:
    """Compute a deterministic state-aware fingerprint from URL, AX structure, control states, modals, and containers."""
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
    ctrl_list = controls or []
    ctrl_tuples = sorted(
        (
            str(c.get("role") or ""),
            str(c.get("name") or ""),
            c.get("checked"),
            bool(c.get("disabled", False)),
            c.get("expanded"),
            c.get("selected"),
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

    digest = _short_sha256(
        f"{norm_url}|{ax_structure_hash}|{control_states_hash}|{modal_state_hash}|{container_state_hash}"
    )
    return StateFingerprint(
        url=norm_url,
        ax_structure_hash=ax_structure_hash,
        control_states_hash=control_states_hash,
        modal_state_hash=modal_state_hash,
        container_state_hash=container_state_hash,
        digest=digest,
    )


class FormFieldEntry(BaseModel):
    """Grounded single field entry for batched fill_form execution."""

    model_config = ConfigDict(extra="forbid", strict=True)

    target_id: int
    value: str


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
        "click", "hover", "type", "select", "fill_form", "handle_dialog",
        "press_key", "wait", "search_snapshot", "navigate_back", "reload", "finish", "stop", "gap",
    ]
    target_id: Optional[int] = None
    text: Optional[str] = None
    option_value: Optional[str] = None
    fields: Optional[list[FormFieldEntry]] = None
    key: Optional[str] = None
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

    def __init__(self, *, max_consecutive_waits: int = 2) -> None:
        self.n_stalls: int = 0
        self.terminal_status: Literal["completed", "max_steps", "timeout", "error"] = "completed"
        self.goal_achieved: bool = False
        self.gap_reason: str = ""
        self.planner_reason: str = ""
        self.last_memory: str = ""
        self.last_request_satisfied: bool = False
        self.last_fingerprint: Optional[StateFingerprint] = None
        self.consecutive_waits: int = 0
        self.max_consecutive_waits: int = max(1, int(max_consecutive_waits))
        self._cross_origin_blocks: int = 0

    def record_wait_outcome(
        self,
        before_fp: StateFingerprint,
        after_fp: StateFingerprint,
    ) -> Optional[str]:
        """Evaluate a wait action using state-aware fingerprints and bound consecutive unchanged waits."""
        self.last_fingerprint = after_fp
        if after_fp != before_fp:
            self.consecutive_waits = 0
            self.n_stalls = max(0, self.n_stalls - 1)
            return None

        self.consecutive_waits += 1
        self.n_stalls += 1
        if self.consecutive_waits >= self.max_consecutive_waits or self.n_stalls >= 2:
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
                self.n_stalls = max(self.n_stalls, 2)
                self.gap_reason = guard.message
                return "TERMINATE_GAP"
            return (
                f"{guard.message} Stay on the current origin—do not click external links. "
                "If all workflow milestones are already satisfied in the current state, call finish "
                "with goal_achieved=True; otherwise choose an in-origin control."
            )
        if guard.code in ("REPEAT_CYCLE_WARNING", "REPEAT_CYCLE_BLOCKED", "DISABLED_TARGET"):
            self.n_stalls += 1
        if guard.code == "REPEAT_CYCLE_BLOCKED" or self.n_stalls >= 2:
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
        if self.n_stalls >= 2:
            self.gap_reason = error_msg
            return "TERMINATE_GAP"
        return (
            f"The previous browser action was blocked by a runtime error: {error_msg}. "
            "Inspect the refreshed snapshot—you may dismiss an overlay with press_key (key='Escape') "
            "or click a visible close control, choose another enabled control, navigate_back, or reload."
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
        Returns 'TERMINATE_GAP' when stalled >= 2, steering text when stalled == 1, or None.
        """
        if decision.memory:
            self.last_memory = decision.memory
        self.last_request_satisfied = decision.is_request_satisfied
        if executed_action != "wait":
            self.consecutive_waits = 0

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
            self.n_stalls = max(0, self.n_stalls - 1)

        if self.n_stalls >= 2:
            self.gap_reason = (
                f"Exploration stalled with unchanged page state fingerprint at '{after_fp.url}'."
                if after_fp is not None
                else "Exploration stalled with no progress across multiple steps."
            )
            return "TERMINATE_GAP"
        if self.n_stalls == 1:
            return (
                "Previous step made no progress or appeared to loop; "
                "do not repeat it—choose a different enabled control, navigate_back, or report gap."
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
            o.outcome_id for o in outcome_tracker.outcomes
            if o.assertion_required and o.status == "pending"
        ]
        if self.n_stalls >= 2:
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
