"""Clean-room Stage-2 TestIR locator grounding, visibility disambiguation, secret binding, and region propagation."""
from __future__ import annotations

import ast
import re
from collections import Counter
from typing import Any, Mapping, Optional, Sequence

from schemas.test_plan_ir import (
    ActionRole,
    ContainerScopeIR,
    FrameSelectorIR,
    LocatorChainIR,
    MatchMode,
    SAFE_UNNAMED_LANDMARK_ROLES,
    ValueSourceKind,
)

_ENV_TEMPLATE_RE = re.compile(r"^\$\{ENV:([A-Z][A-Z0-9_]*)\}$")
_SEARCH_OR_FILTER_NAME_RE = re.compile(
    r"\b(?:search|filter|query|find|lookup|keyword|hints?|typeahead|autocomplete|username|user\s*name|email|sku|status|category|brand|vendor)\b",
    re.I,
)
_CREDENTIAL_FIELD_RE = re.compile(r"\b(?:pass(?:word|code)?|secret|token|pin|otp|user(?:name)?|email|login)\b", re.I)


def _parse_field_meta(raw_field: Any) -> dict[str, Any]:
    if isinstance(raw_field, dict):
        return raw_field
    if isinstance(raw_field, str) and raw_field.strip().startswith("{"):
        try:
            parsed = ast.literal_eval(raw_field.strip())
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, SyntaxError):
            return {}
    return {}


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return default


def _landmark_role_counts(snapshot_records: Sequence[Sequence[Any]] | None) -> Counter[str]:
    counts: Counter[str] = Counter()
    for rec in snapshot_records or ():
        if isinstance(rec, (list, tuple)) and len(rec) >= 3 and rec[2]:
            counts[str(rec[2]).strip().lower()] += 1
    return counts


def extract_sibling_combobox_options(before_snapshot: Optional[str]) -> list[dict[str, Any]]:
    """Extract compact unnamed combobox option metadata from an AX snapshot before stripping `before_snapshot`.

    Returns list of `{"ref": cb_ref, "options": [...]}` in document order.
    """
    if not before_snapshot or "combobox" not in before_snapshot:
        return []
    lines = before_snapshot.splitlines()
    combos: list[dict[str, Any]] = []
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        m_cb = re.match(r'^(\s*)-\s*combobox\b(.*)$', ln)
        if m_cb:
            rest = m_cb.group(2)
            # Only consider unnamed comboboxes (no quoted accessible name right after `combobox`)
            if not re.match(r'^\s*"[^"]+"', rest):
                cb_indent = len(m_cb.group(1))
                m_ref = re.search(r"\[ref=([^\]]+)\]", rest)
                cb_ref = m_ref.group(1).strip() if m_ref else ""
                opts: list[str] = []
                j = i + 1
                while j < n:
                    sub = lines[j]
                    if not sub.strip():
                        j += 1
                        continue
                    sub_indent = len(sub) - len(sub.lstrip(" "))
                    if sub_indent <= cb_indent:
                        break
                    m_opt = re.match(r'^\s*-\s*option\s+"([^"]+)"', sub)
                    if m_opt:
                        opt_txt = m_opt.group(1).strip()
                        if opt_txt and len(opt_txt) <= 40:
                            opts.append(opt_txt)
                    j += 1
                combos.append({"ref": cb_ref, "options": opts[:20]})
                i = j
                continue
        i += 1
    return combos


def extract_unique_combobox_option_anchor(
    before_snapshot: Optional[str],
    target_ref: Optional[str] = None,
    observed_index: int = 0,
    sibling_combobox_options: Sequence[Mapping[str, Any]] | None = None,
) -> Optional[str]:
    """Return a distinctive child `<option>` text for an unnamed combobox via set-difference across sibling comboboxes.

    Works from either raw `before_snapshot` or compact `sibling_combobox_options` metadata preserved
    by `trace_synthesis.py` after stripping `before_snapshot`.
    Returns an option string ONLY if it appears in the target unnamed combobox and in ZERO competing
    unnamed comboboxes. Returns None when no distinctive option exists (fail-closed).
    """
    raw_combos = (
        extract_sibling_combobox_options(before_snapshot)
        if before_snapshot
        else [dict(c) for c in (sibling_combobox_options or ()) if isinstance(c, Mapping)]
    )
    if not raw_combos:
        return None
    combos: list[tuple[str, list[str]]] = [
        (str(c.get("ref") or "").strip(), [str(o).strip() for o in (c.get("options") or ()) if str(o).strip()])
        for c in raw_combos
    ]

    target_idx: Optional[int] = None
    if target_ref:
        for idx_c, (c_ref, _) in enumerate(combos):
            if c_ref == target_ref:
                target_idx = idx_c
                break
    if target_idx is None and 0 <= observed_index < len(combos):
        target_idx = observed_index
    if target_idx is None:
        return None

    target_opts = combos[target_idx][1]
    if not target_opts:
        return None

    sibling_opts: set[str] = set()
    for idx_c, (_, opts) in enumerate(combos):
        if idx_c != target_idx:
            sibling_opts.update(o.lower() for o in opts)

    for opt in target_opts:
        if opt.lower() not in sibling_opts:
            return opt
    return None


def strip_occluded_background_navigation_scope(
    target: dict[str, Any],
    *,
    active_overlay: bool = False,
) -> None:
    """When an overlay/dialog/modal/popup is active, never let a clicked target inherit a background `navigation` landmark."""
    if not active_overlay or not isinstance(target, dict):
        return
    lm = target.get("landmark")
    if isinstance(lm, Mapping) and str(lm.get("role") or "").strip().lower() == "navigation":
        target.pop("landmark", None)
    cap = str(target.get("captured_locator") or "")
    if re.search(r"getByRole\(\s*['\"]navigation['\"]", cap):
        target.pop("captured_locator", None)
        target["captured_locator_verified"] = False


def choose_preferred_duplicate_index(
    candidates: Sequence[Mapping[str, Any]],
    fallback_index: int = 0,
) -> int:
    """Prefer the first visible, pointer-hittable, non-occluded candidate among duplicate `(role, name)` controls."""
    if not candidates:
        return max(0, int(fallback_index))
    for c in candidates:
        if bool(c.get("visible")) and bool(c.get("pointer_hittable")) and not bool(c.get("occluded")):
            return max(0, int(c.get("index", 0)))
    for c in candidates:
        if bool(c.get("visible")) and not bool(c.get("occluded")):
            return max(0, int(c.get("index", 0)))
    for c in candidates:
        if bool(c.get("visible")):
            return max(0, int(c.get("index", 0)))
    return max(0, int(fallback_index))


def resolve_unnamed_control_locator(
    target: Mapping[str, Any],
    property_name: str,
    frames: Sequence[FrameSelectorIR],
    snapshot_records: Sequence[Sequence[Any]] | None = None,
    *,
    is_zero_box: bool = False,
    before_snapshot: Optional[str] = None,
) -> Optional[LocatorChainIR]:
    """Resolve an unnamed control via ranked direct identity before unique landmark scoping.

    Priority ladder:
      1. test_id (`getByTestId`)
      2. placeholder (`getByPlaceholder` from `target.placeholder` or `field.placeholder`)
      3. label (`getByLabel` from `target.label` / `target.aria_label` / `field.label`)
      4. title (`getByTitle` from `target.title` / `field.title`)
      5. unique safe landmark `ContainerScopeIR` (never unnamed `form`, never non-unique `navigation`)
      6. iframe-scoped `MatchMode.NONE` when `frames` is non-empty
    """
    role = str(target.get("role") or "").strip().lower() or None
    field_meta = _parse_field_meta(target.get("field"))
    obs_cnt = _safe_int(target.get("observed_count"), 1)
    obs_idx = _safe_int(target.get("observed_index"), 0) if obs_cnt > 1 else None
    frame_list = list(frames)

    # 1. Explicit test_id
    test_id = str(target.get("test_id") or target.get("data_testid") or field_meta.get("data-testid") or "").strip()
    if test_id:
        return LocatorChainIR(
            property_name=property_name,
            frames=frame_list,
            observed_role=role,
            match_mode=MatchMode.TEST_ID,
            value=test_id,
            nth_index=obs_idx,
            is_zero_box_wrapper=is_zero_box,
        )

    # 2. Placeholder (direct or field metadata, skipping generic role-name echoes)
    placeholder = str(target.get("placeholder") or field_meta.get("placeholder") or "").strip()
    if placeholder and placeholder.lower() != (role or ""):
        return LocatorChainIR(
            property_name=property_name,
            frames=frame_list,
            observed_role=role,
            match_mode=MatchMode.PLACEHOLDER_EXACT,
            value=placeholder,
            nth_index=obs_idx,
            is_zero_box_wrapper=is_zero_box,
        )

    # 3. Label / aria-label (skipping generic role-name echoes like "combobox")
    label = str(target.get("label") or target.get("aria_label") or field_meta.get("label") or "").strip()
    if label and label.lower() != (role or ""):
        return LocatorChainIR(
            property_name=property_name,
            frames=frame_list,
            observed_role=role,
            match_mode=MatchMode.LABEL_EXACT,
            value=label,
            nth_index=obs_idx,
            is_zero_box_wrapper=is_zero_box,
        )

    # 4. Title attribute
    title = str(target.get("title") or field_meta.get("title") or "").strip()
    if title and title.lower() != (role or ""):
        return LocatorChainIR(
            property_name=property_name,
            frames=frame_list,
            observed_role=role,
            match_mode=MatchMode.TITLE_EXACT,
            value=title,
            nth_index=obs_idx,
            is_zero_box_wrapper=is_zero_box,
        )

    if not role:
        return None

    # 5a. For duplicate unnamed comboboxes (obs_cnt > 1), prefer distinctive `<option>` text anchor over `.nth(k)`
    sibling_opts = target.get("sibling_combobox_options") if isinstance(target.get("sibling_combobox_options"), Sequence) else None
    if role == "combobox" and obs_cnt > 1 and (before_snapshot or sibling_opts):
        unique_opt = extract_unique_combobox_option_anchor(
            before_snapshot,
            target_ref=str(target.get("ref") or "").strip() or None,
            observed_index=_safe_int(target.get("observed_index"), 0),
            sibling_combobox_options=sibling_opts,
        )
        if unique_opt:
            return LocatorChainIR(
                property_name=property_name,
                frames=frame_list,
                role=role,
                match_mode=MatchMode.NONE,
                has_text=unique_opt,
                is_zero_box_wrapper=is_zero_box,
            )

    # 5. Unique safe landmark container scope (never unnamed `form`, never non-unique `navigation`)
    lm = target.get("landmark") if isinstance(target.get("landmark"), Mapping) else None
    if lm:
        lm_role = str(lm.get("role") or "").strip().lower()
        lm_name = str(lm.get("name") or "").strip()
        if lm_role and lm_name:
            try:
                scope = ContainerScopeIR(role=lm_role, match_mode=MatchMode.EXACT, name=lm_name)
                return LocatorChainIR(
                    property_name=property_name,
                    frames=frame_list,
                    container=scope,
                    role=role,
                    match_mode=MatchMode.NONE,
                    nth_index=obs_idx,
                    is_zero_box_wrapper=is_zero_box,
                )
            except ValueError:
                pass
        elif lm_role in SAFE_UNNAMED_LANDMARK_ROLES:
            lm_counts = _landmark_role_counts(snapshot_records)
            if lm_counts.get(lm_role, 0) <= 1:
                scope = ContainerScopeIR(role=lm_role, match_mode=MatchMode.NONE)
                return LocatorChainIR(
                    property_name=property_name,
                    frames=frame_list,
                    container=scope,
                    role=role,
                    match_mode=MatchMode.NONE,
                    nth_index=obs_idx,
                    is_zero_box_wrapper=is_zero_box,
                )

    # 6. Distinctive child `<option>` text anchor for unnamed comboboxes (strict set-difference vs siblings)
    sibling_opts = target.get("sibling_combobox_options") if isinstance(target.get("sibling_combobox_options"), Sequence) else None
    if role == "combobox" and (before_snapshot or sibling_opts):
        unique_opt = extract_unique_combobox_option_anchor(
            before_snapshot,
            target_ref=str(target.get("ref") or "").strip() or None,
            observed_index=_safe_int(target.get("observed_index"), 0),
            sibling_combobox_options=sibling_opts,
        )
        if unique_opt:
            return LocatorChainIR(
                property_name=property_name,
                frames=frame_list,
                role=role,
                match_mode=MatchMode.NONE,
                has_text=unique_opt,
                is_zero_box_wrapper=is_zero_box,
            )

    # 7. Frame-scoped unnamed role (valid when inside an explicit iframe frameLocator)
    if frame_list:
        return LocatorChainIR(
            property_name=property_name,
            frames=frame_list,
            role=role,
            match_mode=MatchMode.NONE,
            nth_index=obs_idx,
            is_zero_box_wrapper=is_zero_box,
        )

    return None


def disambiguate_locator_with_visibility(
    loc: LocatorChainIR,
    snapshot_nodes: Sequence[Mapping[str, Any]] | None,
    *,
    is_negative_assertion: bool = False,
) -> LocatorChainIR:
    """Prefer unique landmark scoping before `.nth(0)`, and add `visible_only=True` on positive `.nth()` locators.

    Never applies `visible_only=True` to negative assertions (`not.toBeVisible` / `not.toContainText`)
    where 0 visible matches would cause Playwright to time out.
    """
    if is_negative_assertion:
        return loc

    # Positive bare text locators with .nth(k) (e.g., modal/summary text collisions) must filter visible first
    if loc.match_mode in (MatchMode.TEXT_EXACT, MatchMode.TEXT_SUBSTRING) and loc.nth_index is not None:
        loc.visible_only = True
        return loc

    if loc.nth_index is None and loc.container is None and loc.role and loc.value and snapshot_nodes:
        role_low = loc.role.strip().lower()
        val_low = loc.value.strip().lower()
        matches = [
            n for n in snapshot_nodes
            if (n.get("role") or "").strip().lower() == role_low
            and (n.get("name") or "").strip().lower() == val_low
        ]
        if len(matches) > 1:
            # Prefer a unique safe landmark containing exactly 1 match before falling back to .nth(0)
            lm_hits: dict[str, list[Mapping[str, Any]]] = {}
            for m in matches:
                lm_r = str(m.get("landmark_role") or "").strip().lower()
                if lm_r in SAFE_UNNAMED_LANDMARK_ROLES:
                    lm_hits.setdefault(lm_r, []).append(m)
            for preferred in ("dialog", "main", "search", "banner", "menu"):
                if len(lm_hits.get(preferred, ())) == 1:
                    loc.container = ContainerScopeIR(role=preferred, match_mode=MatchMode.NONE)
                    return loc
            loc.visible_only = True
            loc.nth_index = 0
    return loc


def classify_action_value_binding(
    step: Mapping[str, Any],
    action_role: ActionRole,
    current_source: ValueSourceKind = ValueSourceKind.LITERAL,
) -> tuple[ValueSourceKind, Optional[str]]:
    """Classify an ActionStepIR fill/type value into a single authoritative ValueSourceKind + optional secret_env_var."""
    raw_cred_env = str(step.get("credential_env") or "").strip()
    raw_val = str(step.get("value") if step.get("value") is not None else (step.get("text") or "")).strip()
    m_env = _ENV_TEMPLATE_RE.match(raw_val)
    env_var = raw_cred_env or (m_env.group(1) if m_env else None)

    if env_var and re.fullmatch(r"[A-Z][A-Z0-9_]*", env_var):
        return ValueSourceKind.SECRET_ENV, env_var

    if current_source in (ValueSourceKind.UNIQUE_VALUE, ValueSourceKind.EXTERNAL_FIXTURE):
        return current_source, None

    target = step.get("target") if isinstance(step.get("target"), Mapping) else {}
    t_role = str(target.get("role") or step.get("role") or "").strip().lower()
    t_name = str(target.get("name") or step.get("name") or "").strip()
    field_meta = _parse_field_meta(target.get("field"))
    is_pwd = str(field_meta.get("type") or "").strip().lower() == "password"

    if action_role == ActionRole.LOGIN_SETUP or is_pwd:
        inferred_env = "TEST_PASSWORD" if is_pwd or re.search(r"\bpass", t_name, re.I) else "TEST_USERNAME"
        if _CREDENTIAL_FIELD_RE.search(t_name) or is_pwd:
            return ValueSourceKind.SECRET_ENV, inferred_env

    # Non-login search/filter fill actions (e.g., table Username filter, catalog Search box)
    if action_role != ActionRole.LOGIN_SETUP:
        reason = str(step.get("reason") or "")
        if (
            t_role == "searchbox"
            or _SEARCH_OR_FILTER_NAME_RE.search(t_name)
            or re.search(r"\b(?:filter|search)\b", reason, re.I)
        ):
            return ValueSourceKind.SEARCH_QUERY, None

    return current_source, None


def extract_step_region_metadata(step: Mapping[str, Any]) -> dict[str, Any]:
    """Extract Stage-1 region metadata (`target_region`, `same_region_*`, `other_region_*`, `active_modal`) from a trace step."""
    rtd = step.get("rendered_text_delta")
    if not isinstance(rtd, Mapping):
        return {}
    meta: dict[str, Any] = {}
    if rtd.get("target_region"):
        meta["target_region"] = str(rtd["target_region"]).strip()
    if rtd.get("active_modal"):
        meta["active_modal"] = True
    for k in ("same_region_added", "other_region_added", "same_region_removed", "other_region_removed"):
        vals = rtd.get(k)
        if isinstance(vals, list) and vals:
            meta[k] = [str(x).strip() for x in vals if str(x).strip()]
    if isinstance(rtd.get("by_region"), Mapping):
        meta["by_region"] = dict(rtd["by_region"])
    return meta


def classify_assertion_region(
    expected_text: Optional[str],
    step_region_meta: Mapping[str, Any] | None,
) -> tuple[Optional[str], Optional[str]]:
    """Return `(region_scope, source_region)` for an assertion text using Stage-1 step region metadata."""
    if not step_region_meta:
        return None, None
    tgt_region = str(step_region_meta.get("target_region") or "").strip() or None
    if step_region_meta.get("active_modal"):
        return "modal", "dialog"

    needle = (expected_text or "").strip().lower()
    if not needle:
        return ("same_region", tgt_region) if tgt_region else (None, None)

    same_pool = list(step_region_meta.get("same_region_added") or ()) + list(step_region_meta.get("same_region_removed") or ())
    other_pool = list(step_region_meta.get("other_region_added") or ()) + list(step_region_meta.get("other_region_removed") or ())

    if any(needle in s.lower() or s.lower() in needle for s in same_pool if s):
        return "same_region", tgt_region

    if any(needle in s.lower() or s.lower() in needle for s in other_pool if s):
        # Identify exact source region from by_region if available
        by_region = step_region_meta.get("by_region")
        if isinstance(by_region, Mapping):
            for reg_name, reg_diff in by_region.items():
                if not isinstance(reg_diff, Mapping):
                    continue
                lines = list(reg_diff.get("added") or ()) + list(reg_diff.get("removed") or ())
                if any(needle in str(ln).lower() or str(ln).lower() in needle for ln in lines if ln):
                    return "other_region", str(reg_name)
        return "other_region", None

    return ("page", tgt_region) if tgt_region else (None, None)
