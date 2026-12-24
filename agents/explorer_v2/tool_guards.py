"""OpenClaw-style pre-execution policy boundary (before_tool_call) for FlowExplorerV2."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

from agents.explorer_v2.perception import build_semantic_target_identity, is_same_origin

SAFE_NETWORK_PROTOCOLS = frozenset({"http:", "https:"})
SAFE_INLINE_LINK_PREFIXES = ("#", "javascript:")
_REPEATABLE_SPA_CONTROL_RE = re.compile(
    r"^(?:[+\-−×]|add|remove|increase|decrease|increment|decrement|next|prev(?:ious)?|load\s+more|show\s+more|page\s*\d*)$"
    r"|\b(?:add\s+to\s+cart|next\s+page|prev(?:ious)?\s+page|load\s+more)\b",
    re.I,
)


@dataclass(frozen=True)
class GuardDecision:
    """Outcome of pre-execution policy evaluation."""

    allowed: bool
    code: str
    message: str


class ToolGuards:
    """Evaluates disabled-target, navigation/protocol, and normalized repeat-cycle invariants."""

    def __init__(self, start_origin: str, *, goal: str = "") -> None:
        self.start_origin = start_origin
        self.goal = goal or ""
        self._attempt_counts: dict[tuple[str, ...], int] = {}
        self._state_action_counts: dict[tuple[str, ...], int] = {}
        self._zero_delta_counts: dict[tuple[str, str, str], int] = {}
        self._wait_seconds_by_state: dict[tuple[str, str], float] = {}
        self._scroll_counts_by_state: dict[tuple[str, str, str], int] = {}

    def record_action_delta(
        self,
        action: str,
        target: dict[str, Any] | None,
        current_url: str,
        *,
        delta_non_empty: bool,
    ) -> GuardDecision:
        """2-strike mechanical circuit breaker ONLY when the exact same (normalized_url, ref, action_type) produces ZERO DOM/URL delta."""
        tgt = target or {}
        ref = str(tgt.get("ref") or tgt.get("name") or "").strip()
        if not ref:
            return GuardDecision(allowed=True, code="OK", message="")
        norm_u = self.normalize_url(current_url)
        key = (norm_u, ref, str(action or "").lower())
        if delta_non_empty:
            self._zero_delta_counts.pop(key, None)
            sem_id = build_semantic_target_identity(action, tgt)
            self._attempt_counts.pop((norm_u, *sem_id), None)
            return GuardDecision(allowed=True, code="OK", message="")
        cnt = self._zero_delta_counts.get(key, 0) + 1
        self._zero_delta_counts[key] = cnt
        if cnt >= 2:
            return GuardDecision(
                allowed=False,
                code="ZERO_DELTA_CIRCUIT_BREAKER",
                message=(
                    f"Circuit breaker: '{action}' on ref '{ref}' at '{norm_u}' produced zero DOM/URL delta "
                    f"{cnt} consecutive times. Choose a different control or finish if goal requirements are already met."
                ),
            )
        return GuardDecision(allowed=True, code="OK", message="")

    @staticmethod
    def normalize_url(url: str) -> str:
        """Normalize trailing slashes; preserve SPA hash routes (#/...) while stripping scroll anchors."""
        parsed = urlparse((url or "").strip())
        path = parsed.path.rstrip("/") or "/"
        frag = (parsed.fragment or "").strip()
        keep_frag = frag.rstrip("/") if frag.startswith("/") else ""
        return urlunparse(
            (parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.params, parsed.query, keep_frag)
        )

    def before_tool_call(
        self,
        action: str,
        target: dict[str, Any] | None,
        current_url: str,
        *,
        text: str = "",
        option_value: str = "",
        key_name: str = "",
        state_fingerprint: str = "",
        record_attempt: bool = True,
        action_intent: str = "",
    ) -> GuardDecision:
        """Evaluate all pre-execution guards before dispatching any MCP browser action."""
        tgt = target or {}

        # 1. Disabled Target Guard
        if action in ("click", "type", "select") and tgt.get("disabled"):
            return GuardDecision(
                allowed=False,
                code="DISABLED_TARGET",
                message=(
                    f"Target {tgt.get('role', 'control')} '{tgt.get('name', '')}' is disabled; "
                    "choose an enabled control, use navigate_back, or report gap."
                ),
            )

        # 1.5 Mechanical 2-strike zero-delta circuit breaker (allows valid in-place mutations with DOM delta)
        norm_u_pre = self.normalize_url(current_url)
        ref_pre = str(tgt.get("ref") or tgt.get("name") or "").strip()
        if ref_pre and self._zero_delta_counts.get((norm_u_pre, ref_pre, str(action or "").lower()), 0) >= 2:
            return GuardDecision(
                allowed=False,
                code="ZERO_DELTA_CIRCUIT_BREAKER",
                message=(
                    f"Circuit breaker: '{action}' on '{tgt.get('name', ref_pre)}' at '{norm_u_pre}' "
                    "already produced zero DOM/URL delta twice; choose another control or finish."
                ),
            )

        # 2. Navigation & Origin Guard (permits empty/'#'/'javascript:' anchors)
        if action == "click" and tgt.get("role") == "link":
            raw_url = (tgt.get("url") or "").strip()
            if raw_url and not raw_url.startswith(SAFE_INLINE_LINK_PREFIXES):
                resolved = urljoin(current_url, raw_url)
                parsed = urlparse(resolved)
                if parsed.scheme and f"{parsed.scheme.lower()}:" not in SAFE_NETWORK_PROTOCOLS:
                    return GuardDecision(
                        allowed=False,
                        code="UNSAFE_PROTOCOL_BLOCKED",
                        message=f"Unsafe navigation protocol '{parsed.scheme}' on '{resolved}' is blocked.",
                    )
                if not is_same_origin(resolved, self.start_origin):
                    return GuardDecision(
                        allowed=False,
                        code="CROSS_ORIGIN_BLOCKED",
                        message=(
                            f"Cross-origin link destination '{resolved}' is outside '{self.start_origin}'; "
                            "choose an in-origin control."
                        ),
                    )

        norm_u = self.normalize_url(current_url)

        # 2.5 Condition-Based Wait Ceiling Guard (allows bounded async polling up to 20s per state)
        if action == "wait":
            wait_key = (norm_u, state_fingerprint or "")
            has_condition = bool(key_name and not key_name.startswith("wait:"))
            req_sec = 5.0
            if key_name and key_name.startswith("wait:"):
                try:
                    raw_sec = float(key_name.split(":", 1)[1])
                    req_sec = max(1.0, min(20.0 if has_condition else 5.0, raw_sec))
                except ValueError:
                    req_sec = 2.0
            elapsed = self._wait_seconds_by_state.get(wait_key, 0.0)
            if has_condition or elapsed < 20.0:
                if elapsed + req_sec <= 20.0:
                    if record_attempt:
                        self._wait_seconds_by_state[wait_key] = elapsed + req_sec
                    return GuardDecision(allowed=True, code="OK", message="")
                return GuardDecision(
                    allowed=False,
                    code="REPEAT_CYCLE_BLOCKED",
                    message=(
                        f"Bounded wait ceiling (20s) reached at '{norm_u}' with unchanged state; "
                        "choose a different control, navigate_back, or report gap."
                    ),
                )

        # 2.6 Scroll Discovery Guard (allows multi-screen scrolling; blocks stuck scrolls on unchanged state)
        if action == "scroll":
            scroll_dir = (key_name or "down").strip().lower()
            skey = (norm_u, state_fingerprint or "", scroll_dir)
            s_count = self._scroll_counts_by_state.get(skey, 0) + (1 if record_attempt else 0)
            if record_attempt:
                self._scroll_counts_by_state[skey] = s_count
            if s_count >= 5:
                return GuardDecision(
                    allowed=False,
                    code="REPEAT_CYCLE_BLOCKED",
                    message=(
                        f"Scroll '{scroll_dir}' repeated {s_count} times on unchanged state at '{norm_u}'; "
                        "choose a visible control, scroll the opposite direction, or call search_snapshot."
                    ),
                )
            return GuardDecision(allowed=True, code="OK", message="")

        # 3. Normalized Repeat & Oscillation Cycle Guard (stable semantic identity — no volatile ref)
        sem_id = build_semantic_target_identity(
            action,
            tgt,
            text=text,
            option_value=option_value,
            key_name=key_name,
        )
        key = (norm_u, *sem_id)
        next_count = self._attempt_counts.get(key, 0) + (1 if record_attempt else 0)
        if record_attempt:
            self._attempt_counts[key] = next_count

        state_count = 0
        if state_fingerprint:
            s_key = (state_fingerprint, *key)
            state_count = self._state_action_counts.get(s_key, 0) + (1 if record_attempt else 0)
            if record_attempt:
                self._state_action_counts[s_key] = state_count

        effective_count = max(next_count, state_count)
        if effective_count >= 3:
            return GuardDecision(
                allowed=False,
                code="REPEAT_CYCLE_BLOCKED",
                message=(
                    f"Action '{action}' on '{tgt.get('name', '')}' at '{key[0]}' repeated {effective_count} times; "
                    "repeat cycle blocked."
                ),
            )
        if effective_count == 2 and self._zero_delta_counts.get((norm_u_pre, ref_pre, str(action or "").lower()), 0) == 0:
            return GuardDecision(
                allowed=False,
                code="REPEAT_CYCLE_WARNING",
                message=(
                    f"Action '{action}' on '{tgt.get('name', '')}' at '{key[0]}' was ALREADY executed; "
                    "check `last_action_delta` and `executed_actions`—if that sub-step already updated the page "
                    "(e.g., badge/counter/state changed), advance immediately to the NEXT step/control, "
                    "or if the goal's target state is ALREADY visible, call action 'finish' with goal_achieved: true."
                ),
            )
        return GuardDecision(allowed=True, code="OK", message="")

    def rollback_attempt(
        self,
        action: str,
        target: dict[str, Any] | None,
        current_url: str,
        *,
        text: str = "",
        option_value: str = "",
        key_name: str = "",
        state_fingerprint: str = "",
    ) -> None:
        """Undo an attempt count when MCP execution fails with a recoverable error."""
        tgt = target or {}
        norm_u = self.normalize_url(current_url)
        if action == "scroll":
            scroll_dir = (key_name or "down").strip().lower()
            skey = (norm_u, state_fingerprint or "", scroll_dir)
            cur_s = self._scroll_counts_by_state.get(skey, 0)
            if cur_s > 1:
                self._scroll_counts_by_state[skey] = cur_s - 1
            elif cur_s == 1:
                self._scroll_counts_by_state.pop(skey, None)
            return

        sem_id = build_semantic_target_identity(
            action,
            tgt,
            text=text,
            option_value=option_value,
            key_name=key_name,
        )
        key = (norm_u, *sem_id)
        cur = self._attempt_counts.get(key, 0)
        if cur > 1:
            self._attempt_counts[key] = cur - 1
        elif cur == 1:
            self._attempt_counts.pop(key, None)

        if state_fingerprint:
            s_key = (state_fingerprint, *key)
            cur_st = self._state_action_counts.get(s_key, 0)
            if cur_st > 1:
                self._state_action_counts[s_key] = cur_st - 1
            elif cur_st == 1:
                self._state_action_counts.pop(s_key, None)

    def clear_click_attempts(self, url: str) -> None:
        """Clear click repeat/state counters for a URL after a form input is modified."""
        norm_u = self.normalize_url(url)
        for k in [k for k in self._attempt_counts if k and k[0] == norm_u and len(k) > 1 and k[1] == "click"]:
            self._attempt_counts.pop(k, None)
        for k in [k for k in self._state_action_counts if len(k) > 2 and k[1] == norm_u and k[2] == "click"]:
            self._state_action_counts.pop(k, None)

    def on_state_transition(self, before_fp: Any, after_fp: Any) -> None:
        """Reset stale repeat counts on navigation/modal changes, and for repeatable SPA controls on same-URL DOM updates."""
        if before_fp is None or after_fp is None or before_fp == after_fp:
            return
        before_url = getattr(before_fp, "url", "")
        after_url = getattr(after_fp, "url", "")
        before_modal = getattr(before_fp, "modal_state_hash", "")
        after_modal = getattr(after_fp, "modal_state_hash", "")
        if not after_url:
            return
        if after_url != before_url or after_modal != before_modal:
            stale = [
                k
                for k in self._attempt_counts
                if k and k[0] == after_url and len(k) > 1 and k[1] != "wait"
            ]
            for k in stale:
                self._attempt_counts.pop(k, None)
            return

        dom_changed = any(
            getattr(after_fp, attr, "") != getattr(before_fp, attr, "")
            for attr in ("container_state_hash", "control_states_hash", "ax_structure_hash")
        )
        if dom_changed:
            stale_repeatable = [
                k
                for k in self._attempt_counts
                if len(k) >= 4
                and k[0] == after_url
                and k[1] == "click"
                and (
                    k[2] in ("checkbox", "radio", "switch", "tab")
                    or bool(_REPEATABLE_SPA_CONTROL_RE.search(k[3] or ""))
                )
            ]
            for k in stale_repeatable:
                self._attempt_counts.pop(k, None)

    # Backwards-compatible alias
    check = before_tool_call