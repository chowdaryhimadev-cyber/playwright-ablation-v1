"""OpenClaw-style pre-execution policy boundary (before_tool_call) for FlowExplorerV2."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

from agents.explorer_v2.perception import build_semantic_target_identity, is_same_origin

SAFE_NETWORK_PROTOCOLS = frozenset({"http:", "https:"})
SAFE_INLINE_LINK_PREFIXES = ("#", "javascript:")


@dataclass(frozen=True)
class GuardDecision:
    """Outcome of pre-execution policy evaluation."""

    allowed: bool
    code: str
    message: str


class ToolGuards:
    """Evaluates disabled-target, navigation/protocol, and normalized repeat-cycle invariants."""

    def __init__(self, start_origin: str) -> None:
        self.start_origin = start_origin
        self._attempt_counts: dict[tuple[str, ...], int] = {}
        self._wait_seconds_by_state: dict[tuple[str, str], float] = {}

    @staticmethod
    def normalize_url(url: str) -> str:
        """Normalize trailing slashes; preserve SPA hash routes (#/...) while stripping scroll anchors."""
        parsed = urlparse((url or "").strip())
        path = parsed.path.rstrip("/") or "/"
        frag = (parsed.fragment or "").strip()
        keep_frag = frag.rstrip("/") if frag.startswith("/") else ""
        return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.params, parsed.query, keep_frag))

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

        # 2. Navigation & Origin Guard (modeled on navigation-guard.ts; permits empty/'#'/'javascript:' anchors)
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

        # 2.5 Condition-Based Wait Ceiling Guard (allows bounded async polling up to 20s per state)
        if action == "wait":
            norm_u = self.normalize_url(current_url)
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

        # 3. Normalized Repeat & Navigation Cycle Guard (stable semantic identity — no volatile ref)
        sem_id = build_semantic_target_identity(
            action,
            tgt,
            text=text,
            option_value=option_value,
            key_name=key_name,
        )
        key = (self.normalize_url(current_url), *sem_id)
        next_count = self._attempt_counts.get(key, 0) + (1 if record_attempt else 0)
        if record_attempt:
            self._attempt_counts[key] = next_count

        if next_count >= 3:
            return GuardDecision(
                allowed=False,
                code="REPEAT_CYCLE_BLOCKED",
                message=(
                    f"Action '{action}' on '{tgt.get('name', '')}' at '{key[0]}' repeated {next_count} times; "
                    "repeat cycle blocked."
                ),
            )
        if next_count == 2:
            return GuardDecision(
                allowed=False,
                code="REPEAT_CYCLE_WARNING",
                message=(
                    f"Action '{action}' on '{tgt.get('name', '')}' at '{key[0]}' was already attempted; "
                    "pick a different control, use navigate_back, or report gap."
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
        sem_id = build_semantic_target_identity(
            action,
            tgt,
            text=text,
            option_value=option_value,
            key_name=key_name,
        )
        key = (self.normalize_url(current_url), *sem_id)
        cur = self._attempt_counts.get(key, 0)
        if cur > 1:
            self._attempt_counts[key] = cur - 1
        elif cur == 1:
            self._attempt_counts.pop(key, None)

    def on_state_transition(self, before_fp: Any, after_fp: Any) -> None:
        """Reset stale repeat counts when navigation or modal state meaningfully transitions."""
        if before_fp is None or after_fp is None or before_fp == after_fp:
            return
        before_url = getattr(before_fp, "url", "")
        after_url = getattr(after_fp, "url", "")
        before_modal = getattr(before_fp, "modal_state_hash", "")
        after_modal = getattr(after_fp, "modal_state_hash", "")
        if after_url != before_url:
            # Clear repeat counts for the destination URL so revisiting after a round-trip is allowed
            stale = [k for k in self._attempt_counts if k and k[0] == after_url and len(k) > 1 and k[1] != "wait"]
            for k in stale:
                self._attempt_counts.pop(k, None)
        elif after_modal != before_modal:
            # Modal opened or closed on same URL: allow interacting with fresh modal controls
            stale = [k for k in self._attempt_counts if k and k[0] == after_url and len(k) > 1 and k[1] != "wait"]
            for k in stale:
                self._attempt_counts.pop(k, None)

    # Backwards-compatible alias
    check = before_tool_call
