"""Clean-room Stage-3 assertion noise filter, checkpoint deduplicator, and per-step region merger.

Keeps utils/ir_compiler.py slim by encapsulating:
- Bare/parenthesized/bracketed counter & badge token rejection
- Cross-step intermediate checkpoint deduplication
- Per-step + unioned Stage-1 region metadata merging (no last-step overwrite)
- Collateral other_region noise suppression while preserving modal and WORKFLOW_OUTCOME checks
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import urlparse

from schemas.test_plan_ir import (
    AssertionIR,
    AssertionKind,
    CheckpointCategory,
    LocatorChainIR,
    SpecCallIR,
)
from utils.locator_resolver import classify_assertion_region, extract_step_region_metadata

# Matches bare numbers, parenthesized/bracketed counts like "(6)", "[12]", "99+", or single-char symbols/icons
_NOISY_COUNTER_OR_BADGE_RE = re.compile(
    r"^(?:[\(\[\{]?\s*[\d,.]+\s*[kKmMbB+]?\s*[\)\]\}]?|[^\w\s]|[\ue000-\uf8ff]+)$"
)
# Matches Private Use Area icon font glyphs (U+E000..U+F8FF) embedded in rendered UI text
_PUA_GLYPH_RE = re.compile(r"[\ue000-\uf8ff]+")


def strip_pua_glyphs(text: Optional[str]) -> str:
    """Strip Unicode Private Use Area icon-font glyphs (U+E000..U+F8FF) and collapse whitespace."""
    if not text or not isinstance(text, str):
        return ""
    return re.sub(r"\s{2,}", " ", _PUA_GLYPH_RE.sub("", text)).strip()
# Matches volatile relative timestamps ("12h ago", "5 minutes ago", "just now", "yesterday")
_RELATIVE_TIMESTAMP_RE = re.compile(
    r"\b(?:\d+\s*(?:s|m|h|d|w|y|sec|secs|second|seconds|min|mins|minute|minutes|"
    r"hr|hrs|hour|hours|day|days|wk|wks|week|weeks|mo|mos|month|months|yr|yrs|year|years)\s+ago|"
    r"just\s+now|yesterday)\b",
    re.I,
)
# Matches broken prose fragments starting with stray closing/separator punctuation (e.g. ") and ...")
_STRAY_LEADING_PUNCT_RE = re.compile(r"^[\)\]\},;:]\s*")
_WORD_RE = re.compile(r"[a-zA-Z]{3,}")


def is_volatile_or_noisy_assertion_text(text: Optional[str]) -> bool:
    """Return True if text is a bare counter, volatile relative timestamp, long prose (>80 chars), or broken fragment."""
    if is_noisy_counter_or_badge_token(text):
        return True
    cleaned = str(text or "").strip()
    if len(cleaned) > 80:
        return True
    if _STRAY_LEADING_PUNCT_RE.match(cleaned):
        return True
    if _RELATIVE_TIMESTAMP_RE.search(cleaned):
        return True
    return False


def did_url_pathname_change(before_url: Optional[str], after_url: Optional[str]) -> bool:
    """Return True when two URLs have different normalized pathnames (suppressing cross-route 'deleted payload' checks)."""
    if not before_url or not after_url:
        return False
    p_before = (urlparse(str(before_url).strip()).path or "/").rstrip("/") or "/"
    p_after = (urlparse(str(after_url).strip()).path or "/").rstrip("/") or "/"
    return p_before != p_after


_INPUT_AX_LINE_RE = re.compile(r"^\s*-\s*(?:textbox|searchbox|spinbutton|combobox|listbox|slider)\b", re.I)


def is_payload_rendered_outside_inputs(
    payload: Optional[str],
    final_rendered_text: str = "",
    final_snapshot: str = "",
) -> bool:
    """Return True if `payload` appears in visible rendered text OUTSIDE `<input>`/`<textarea>`/`<select>` values."""
    val = str(payload or "").strip()
    if not val:
        return False
    val_low = val.lower()
    if final_rendered_text:
        if val_low in str(final_rendered_text).lower():
            return True
    if final_snapshot:
        for ln in str(final_snapshot).splitlines():
            if _INPUT_AX_LINE_RE.match(ln):
                continue
            if val_low in ln.lower():
                return True
    return False


def supersede_batch_state_checkpoints(
    spec_flow: list[SpecCallIR],
    loc_by_prop: Mapping[str, LocatorChainIR],
) -> list[SpecCallIR]:
    """Within each contiguous assertion batch (between `pom_call`/`goto`), retain only the latest state checkpoint
    (`toHaveValue`, `toBeChecked`, `not.toBeChecked`) per normalized `(role, name)` control."""
    state_kinds = {
        AssertionKind.TO_HAVE_VALUE,
        AssertionKind.TO_BE_CHECKED,
    }

    def _control_identity(a: AssertionIR) -> Optional[tuple[str, str]]:
        if not a.target_property or a.target_property not in loc_by_prop:
            return None
        loc = loc_by_prop[a.target_property]
        role = str(loc.role or loc.observed_role or "").strip().lower()
        name = str(loc.value or "").strip().lower()
        if not role and not name:
            return None
        return (role, name)

    out: list[SpecCallIR] = []
    batch: list[SpecCallIR] = []

    def _flush_batch() -> None:
        if not batch:
            return
        last_idx_by_ctrl: dict[tuple[str, str], int] = {}
        for idx, sc in enumerate(batch):
            if sc.step_type == "assertion" and sc.assertion is not None and sc.assertion.kind in state_kinds:
                cid = _control_identity(sc.assertion)
                if cid is not None:
                    last_idx_by_ctrl[cid] = idx
        for idx, sc in enumerate(batch):
            if sc.step_type == "assertion" and sc.assertion is not None and sc.assertion.kind in state_kinds:
                cid = _control_identity(sc.assertion)
                if cid is not None and last_idx_by_ctrl.get(cid) != idx:
                    continue
            out.append(sc)
        batch.clear()

    for sc in spec_flow:
        if sc.step_type == "assertion":
            batch.append(sc)
        else:
            _flush_batch()
            out.append(sc)
    _flush_batch()
    return out


def is_noisy_counter_or_badge_token(text: Optional[str]) -> bool:
    """Return True if text is a bare/parenthesized/bracketed numeric counter or 1-char glyph."""
    if not text or not isinstance(text, str):
        return True
    cleaned = text.strip()
    if not cleaned:
        return True
    if len(cleaned) <= 1:
        return True
    return bool(_NOISY_COUNTER_OR_BADGE_RE.match(cleaned))


def deduplicate_intermediate_checkpoints(
    points: Sequence[tuple[int, AssertionIR]],
) -> list[tuple[int, AssertionIR]]:
    """Keep at most one intermediate STATE_TRANSITION text checkpoint per `(kind, target_anchor, expected_value)`.

    Prevents static sibling rows or repeated unchanged states from emitting duplicate
    `toContainText` / `toHaveText` assertions on consecutive steps while preserving
    distinct creation/filter `toBeVisible` checkpoints across navigation steps.
    """
    out: list[tuple[int, AssertionIR]] = []
    seen: set[tuple[str, str, str]] = set()
    for step_pos, assertion in points:
        cp = assertion.checkpoint
        is_state_text_cp = (
            assertion.kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT)
            and (cp is None or cp.category == CheckpointCategory.STATE_TRANSITION)
        )
        if not is_state_text_cp:
            out.append((step_pos, assertion))
            continue
        anchor = ""
        if cp is not None:
            m_q = re.search(r"'([^']+)'", cp.expected_state or "")
            anchor = m_q.group(1).strip().lower() if m_q else (cp.target_node_or_container or "").strip().lower()
        exp_val = (assertion.expected_value or assertion.expected_regex_pattern or "").strip().lower()
        sig = (assertion.kind.value, anchor, exp_val)
        if sig in seen:
            continue
        seen.add(sig)
        out.append((step_pos, assertion))
    return out


def merge_step_region_metadata(
    actions: Sequence[Mapping[str, Any]],
) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    """Build per-step region metadata AND a unioned workflow-level region map (never overwriting earlier steps)."""
    by_step: dict[int, dict[str, Any]] = {}
    union_same_added: list[str] = []
    union_other_added: list[str] = []
    union_same_removed: list[str] = []
    union_other_removed: list[str] = []
    union_by_region: dict[str, dict[str, list[str]]] = {}
    last_target_region: Optional[str] = None
    any_modal = False

    def _extend_unique(dst: list[str], src: Sequence[str]) -> None:
        seen_s = set(dst)
        for item in src:
            if item and item not in seen_s:
                seen_s.add(item)
                dst.append(item)

    for idx, act in enumerate(actions):
        if not isinstance(act, Mapping):
            continue
        rm = extract_step_region_metadata(act)
        if not rm:
            continue
        s_idx = act.get("step_index") if isinstance(act.get("step_index"), int) else idx
        by_step[s_idx] = rm
        if rm.get("target_region"):
            last_target_region = str(rm["target_region"])
        if rm.get("active_modal"):
            any_modal = True
        _extend_unique(union_same_added, rm.get("same_region_added") or ())
        _extend_unique(union_other_added, rm.get("other_region_added") or ())
        _extend_unique(union_same_removed, rm.get("same_region_removed") or ())
        _extend_unique(union_other_removed, rm.get("other_region_removed") or ())
        for rk, rdiff in (rm.get("by_region") or {}).items():
            if not isinstance(rdiff, Mapping):
                continue
            bucket = union_by_region.setdefault(str(rk), {"added": [], "removed": []})
            _extend_unique(bucket["added"], [str(x) for x in (rdiff.get("added") or ())])
            _extend_unique(bucket["removed"], [str(x) for x in (rdiff.get("removed") or ())])

    unioned: dict[str, Any] = {}
    if last_target_region:
        unioned["target_region"] = last_target_region
    if any_modal:
        unioned["active_modal"] = True
    if union_same_added:
        unioned["same_region_added"] = union_same_added
    if union_other_added:
        unioned["other_region_added"] = union_other_added
    if union_same_removed:
        unioned["same_region_removed"] = union_same_removed
    if union_other_removed:
        unioned["other_region_removed"] = union_other_removed
    if union_by_region:
        unioned["by_region"] = union_by_region
    return by_step, unioned


def resolve_assertion_region(
    assertion: AssertionIR,
    loc_by_prop: Mapping[str, LocatorChainIR],
    step_regions_by_idx: Mapping[int, dict[str, Any]],
    unioned_region_meta: Mapping[str, Any],
) -> tuple[Optional[str], Optional[str]]:
    """Resolve `(region_scope, source_region)` using the assertion's originating step first, then unioned pools."""
    exp_txt = assertion.expected_value
    if not exp_txt and assertion.target_property and assertion.target_property in loc_by_prop:
        exp_txt = loc_by_prop[assertion.target_property].value

    # Try originating step's region metadata if checkpoint carries step_id like "step_1"
    if assertion.checkpoint and assertion.checkpoint.step_id:
        m = re.match(r"^step_(\d+)$", assertion.checkpoint.step_id.strip())
        if m:
            step_num = int(m.group(1))
            for cand_idx in (step_num - 1, step_num):
                if cand_idx in step_regions_by_idx:
                    scope, src = classify_assertion_region(exp_txt, step_regions_by_idx[cand_idx])
                    if scope in ("same_region", "other_region", "modal"):
                        return scope, src

    return classify_assertion_region(exp_txt, unioned_region_meta)


def filter_noisy_other_region_assertions(
    spec_flow: list[SpecCallIR],
    loc_by_prop: Mapping[str, LocatorChainIR],
    *,
    workflow_goal: str = "",
) -> list[SpecCallIR]:
    """Drop collateral `other_region` sidebar/aside assertions when stronger same-region/URL/outcome checks exist.

    Always preserves:
    - All non-assertion calls (`goto`, `pom_call`)
    - All `same_region`, `modal`, `to_have_url`, and `WORKFLOW_OUTCOME` assertions
    - Any assertion whose text overlaps with workflow goal terms
    - At least one assertion overall (never empties the assertion suite)
    """
    # Sanitize Unicode PUA icon-font glyphs (U+E000..U+F8FF) out of text assertions unconditionally
    sanitized_flow: list[SpecCallIR] = []
    for sc in spec_flow:
        if (
            sc.step_type == "assertion"
            and sc.assertion is not None
            and sc.assertion.kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT)
            and sc.assertion.expected_value
            and _PUA_GLYPH_RE.search(sc.assertion.expected_value)
        ):
            cleaned_val = strip_pua_glyphs(sc.assertion.expected_value)
            if cleaned_val:
                sanitized_flow.append(
                    sc.model_copy(update={"assertion": sc.assertion.model_copy(update={"expected_value": cleaned_val})})
                )
            continue
        sanitized_flow.append(sc)
    spec_flow = sanitized_flow

    goal_words = {w.lower() for w in _WORD_RE.findall(workflow_goal or "")}
    assertions = [sc for sc in spec_flow if sc.step_type == "assertion" and sc.assertion is not None]
    if len(assertions) <= 1:
        return spec_flow

    has_strong_anchor = any(
        sc.assertion.kind == AssertionKind.TO_HAVE_URL
        or sc.assertion.region_scope in ("same_region", "modal")
        or (sc.assertion.checkpoint is not None and sc.assertion.checkpoint.category == CheckpointCategory.WORKFLOW_OUTCOME)
        for sc in assertions
        if sc.assertion is not None
    )
    if not has_strong_anchor:
        return spec_flow

    filtered: list[SpecCallIR] = []
    remaining_assertions = 0
    for sc in spec_flow:
        if sc.step_type != "assertion" or sc.assertion is None:
            filtered.append(sc)
            continue
        a = sc.assertion
        is_outcome = a.checkpoint is not None and a.checkpoint.category == CheckpointCategory.WORKFLOW_OUTCOME
        exp_txt = a.expected_value or (loc_by_prop[a.target_property].value if a.target_property in loc_by_prop else "") or ""
        if (
            a.kind in (AssertionKind.TO_BE_VISIBLE, AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT)
            and exp_txt
        ):
            _clean_exp = exp_txt.strip()
            if (
                len(_clean_exp) > 80
                or _STRAY_LEADING_PUNCT_RE.match(_clean_exp)
                or _RELATIVE_TIMESTAMP_RE.search(_clean_exp)
            ):
                continue
        if a.region_scope == "other_region" and not is_outcome and a.kind != AssertionKind.TO_HAVE_URL:
            a_words = {w.lower() for w in _WORD_RE.findall(exp_txt)}
            if not (goal_words and (a_words & goal_words)):
                continue
        filtered.append(sc)
        remaining_assertions += 1

    return filtered if remaining_assertions >= 1 else spec_flow
