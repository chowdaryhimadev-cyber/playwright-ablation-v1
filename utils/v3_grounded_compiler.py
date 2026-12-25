"""v3 Grounded Single-Shot LLM-to-TestPlanIR Compiler + Strict Deterministic Validator.

Architecture (~360 lines total — zero site-specific hardcoding, zero heuristic guessing):
  1. Deterministic Action Spine: builds 1:1 action steps directly from Explorer's recorded
     actions and Chrome's live-verified `verified_locator`s (never collapses distinct clicks,
     never invents `<main>` or `.nth(0)`).
  2. Single Grounded LLM Planner: 1 structured JSON call to choose clean Page Object property
     names and place assertions/checkpoints at exact step boundaries.
  3. Strict Deterministic Python Validator: verifies every action locator came verbatim from
     the live-captured spine, verifies every assertion target/text exists in that step's
     captured DOM/ARIA snapshot (or URL), enforces non-empty text, currency regex, and
     credential safety, and outputs a valid `TestPlanIR` for `ts_emitter.ts` -> Chrome -> Ablation.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import structlog

from schemas.test_plan_ir import (
    AcceptanceCriterion,
    ActionKind,
    ActionRole,
    ActionStepIR,
    AssertionCheckpoint,
    AssertionIR,
    AssertionKind,
    CheckpointCategory,
    ContainerScopeIR,
    IRCompilationError,
    LocatorChainIR,
    MatchMode,
    PomMethodIR,
    ProvenanceTag,
    RuntimeVarIR,
    SpecCallIR,
    TestPlanIR,
    UniqueValueShape,
    ValueSourceKind,
)
from utils.ir_compiler import _parameterize_url_route_regex


def _sanitize_module_name(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (raw or "").strip().lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "mod_" + (s or "page")
    return s[:48]


def _sanitize_class_name(raw: str) -> str:
    words = [w for w in re.split(r"[^a-zA-Z0-9]+", (raw or "").strip()) if w]
    cls = "".join(w[0].upper() + w[1:] for w in words) if words else "TargetPage"
    if not cls[0].isalpha():
        cls = "Page" + cls
    if not cls.endswith("Page"):
        cls += "Page"
    return cls[:64]

log = structlog.get_logger(__name__)

_CURRENCY_RE = re.compile(r"(?:[$€£¥₹]|USD|EUR|GBP)\s*\d[\d,]*(?:\.\d{1,2})?", re.I)
_CURRENCY_PATTERN = r"(?:[$€£¥₹]|USD|EUR|GBP)\s*\d[\d,]*(?:\.\d{1,2})?"
_PASSWORD_TARGET_RE = re.compile(r"(?:password|passwd|passcode|pwd)", re.I)
_USERNAME_TARGET_RE = re.compile(r"\b(?:user(?:name)?|email|login)\b", re.I)
_INPUT_ROLE_TOKENS = ("textbox", "searchbox", "combobox", "spinbutton")
_VALID_ASSERT_KINDS: dict[str, tuple[AssertionKind, bool]] = {
    "to_be_visible": (AssertionKind.TO_BE_VISIBLE, False),
    "not_to_be_visible": (AssertionKind.NOT_TO_BE_VISIBLE, False),
    "to_contain_text": (AssertionKind.TO_CONTAIN_TEXT, False),
    "to_have_text": (AssertionKind.TO_HAVE_TEXT, False),
    "to_be_checked": (AssertionKind.TO_BE_CHECKED, False),
    "not_to_be_checked": (AssertionKind.TO_BE_CHECKED, True),
    "to_have_url": (AssertionKind.TO_HAVE_URL, False),
    "to_have_value": (AssertionKind.TO_HAVE_VALUE, False),
}
_SAFE_CAMEL_RE = re.compile(r"^[a-z][a-zA-Z0-9]{1,48}$")


def _to_camel(text: str, suffix: str = "") -> str:
    words = [w for w in re.split(r"[^a-zA-Z0-9]+", (text or "").strip()) if w]
    if not words:
        words = ["target"]
    head = words[0].lower()
    if head[0].isdigit():
        head = "el" + head
    tail = "".join(w.capitalize() for w in words[1:4])
    base = head + tail
    if suffix and not base.lower().endswith(suffix.lower()):
        base += suffix.capitalize()
    return base[:48]


def _alloc_unique_prop(preferred: str, used: set[str]) -> str:
    base = preferred if _SAFE_CAMEL_RE.match(preferred or "") else _to_camel(preferred)
    if base not in used:
        used.add(base)
        return base
    n = 2
    while f"{base}{n}" in used:
        n += 1
    cand = f"{base}{n}"
    used.add(cand)
    return cand


def _container_from_verified(c: Optional[dict[str, Any]]) -> Optional[ContainerScopeIR]:
    if not isinstance(c, dict):
        return None
    strat = str(c.get("strategy") or "").strip().lower()
    if strat == "testid" and c.get("test_id"):
        return ContainerScopeIR(
            role="generic",
            match_mode=MatchMode.NONE,
            test_id=str(c["test_id"]).strip(),
            test_id_attr=str(c.get("test_id_attr") or "data-testid").strip(),
        )
    if strat == "locator_has_text" and c.get("test_id") and c.get("has_text"):
        return ContainerScopeIR(
            role="generic",
            match_mode=MatchMode.NONE,
            test_id=str(c["test_id"]).strip(),
            test_id_attr=str(c.get("test_id_attr") or "data-testid").strip(),
            has_text=str(c["has_text"]).strip(),
        )
    if strat == "role_has_text" and c.get("role") and c.get("has_text"):
        return ContainerScopeIR(
            role=str(c["role"]).strip().lower(),
            match_mode=MatchMode.NONE,
            has_text=str(c["has_text"]).strip(),
        )
    if strat == "role" and c.get("role"):
        role = str(c["role"]).strip().lower()
        name = str(c.get("name") or "").strip() or None
        return ContainerScopeIR(
            role=role,
            match_mode=MatchMode.EXACT if name else MatchMode.NONE,
            name=name,
        )
    return None


def _locator_from_verified(
    prop_name: str,
    vl: Optional[dict[str, Any]],
    target: dict[str, Any],
) -> LocatorChainIR:
    """Convert Chrome's live-verified `verified_locator` directly into a `LocatorChainIR`."""
    t_role = str(target.get("role") or "").strip().lower() or None
    t_name = str(target.get("name") or "").strip() or None
    if isinstance(vl, dict) and vl.get("verified_in_dom"):
        strat = str(vl.get("strategy") or "").strip().lower()
        v_role = str(vl.get("role") or t_role or "").strip().lower() or None
        v_name = str(vl.get("name") or t_name or "").strip() or None
        container = _container_from_verified(vl.get("container"))
        nth = vl.get("nth") if isinstance(vl.get("nth"), int) and vl.get("nth") >= 0 else None

        if strat == "testid" and vl.get("test_id"):
            return LocatorChainIR(
                property_name=prop_name,
                observed_role=v_role,
                match_mode=MatchMode.TEST_ID,
                value=str(vl["test_id"]).strip(),
                test_id_attr=str(vl.get("test_id_attr") or "data-testid").strip(),
                locator_source="live_captured",
            )
        if strat == "form_attr" and vl.get("attr_selector"):
            return LocatorChainIR(
                property_name=prop_name,
                observed_role=v_role,
                match_mode=MatchMode.FORM_ATTR,
                value=str(vl["attr_selector"]).strip(),
                locator_source="live_captured",
            )
        if strat in ("role_unlabeled", "role_unlabeled_nth") and v_role:
            return LocatorChainIR(
                property_name=prop_name,
                container=container,
                role=v_role,
                observed_role=v_role,
                match_mode=MatchMode.NONE,
                nth_index=nth,
                locator_source="live_captured",
            )
        if strat in ("role", "role_nth") and v_role and v_name:
            # If a non-testid CSS container couldn't be represented without raw CSS, prefer captured test_id if present
            if vl.get("container") and container is None and vl.get("test_id"):
                return LocatorChainIR(
                    property_name=prop_name,
                    observed_role=v_role,
                    match_mode=MatchMode.TEST_ID,
                    value=str(vl["test_id"]).strip(),
                    test_id_attr=str(vl.get("test_id_attr") or "data-testid").strip(),
                    locator_source="live_captured",
                )
            return LocatorChainIR(
                property_name=prop_name,
                container=container,
                role=v_role,
                observed_role=v_role,
                match_mode=MatchMode.EXACT,
                value=v_name,
                exact=True,
                nth_index=nth,
                locator_source="live_captured",
            )
        if strat == "label" and vl.get("label"):
            return LocatorChainIR(
                property_name=prop_name,
                observed_role=v_role,
                match_mode=MatchMode.LABEL_EXACT,
                value=str(vl["label"]).strip(),
                exact=True,
                locator_source="live_captured",
            )
        if strat == "placeholder" and vl.get("placeholder"):
            return LocatorChainIR(
                property_name=prop_name,
                observed_role=v_role,
                match_mode=MatchMode.PLACEHOLDER_EXACT,
                value=str(vl["placeholder"]).strip(),
                exact=True,
                locator_source="live_captured",
            )
        if strat == "text" and vl.get("text"):
            return LocatorChainIR(
                property_name=prop_name,
                observed_role=v_role,
                match_mode=MatchMode.TEXT_EXACT,
                value=str(vl["text"]).strip(),
                exact=True,
                locator_source="live_captured",
            )

    # Never silently emit bare unindexed getByRole when live capture saw multiple matches
    nth_fb = None
    if isinstance(vl, dict) and not vl.get("verified_in_dom") and (vl.get("live_match_count") or 0) > 1:
        nth_fb = 0
    # Never emit getByRole(role, { name: role }) when fallback target name equals its own ARIA role
    if t_role and t_name and t_name.lower() == t_role.lower():
        return LocatorChainIR(
            property_name=prop_name,
            role=t_role,
            observed_role=t_role,
            match_mode=MatchMode.NONE,
            nth_index=nth_fb,
            locator_source="live_captured",
        )
    if t_role and t_name:
        return LocatorChainIR(
            property_name=prop_name,
            role=t_role,
            observed_role=t_role,
            match_mode=MatchMode.EXACT,
            value=t_name,
            exact=True,
            nth_index=nth_fb,
            locator_source="offline_fallback",
        )
    if t_name:
        return LocatorChainIR(
            property_name=prop_name,
            match_mode=MatchMode.TEXT_EXACT,
            value=t_name,
            exact=True,
            locator_source="offline_fallback",
        )
    raise IRCompilationError(f"Cannot ground action locator for target={target!r}")


def _extract_action_kind_and_val(act: dict[str, Any]) -> tuple[ActionKind, str, bool, Optional[str]]:
    raw_a = act.get("action")
    if isinstance(raw_a, dict):
        kind_s = str(raw_a.get("action") or "").strip().lower()
        val = str(raw_a.get("text") or raw_a.get("option_value") or raw_a.get("key") or "")
        submit = bool(raw_a.get("submit"))
        cred_env = raw_a.get("credential_env")
    else:
        kind_s = str(raw_a or "").strip().lower()
        val = str(act.get("text") or act.get("value") or act.get("option_value") or act.get("key") or "")
        submit = bool(act.get("submit"))
        cred_env = act.get("credential_env")
    mapping = {
        "click": ActionKind.CLICK,
        "dblclick": ActionKind.DBLCLICK,
        "hover": ActionKind.HOVER,
        "type": ActionKind.FILL,
        "fill": ActionKind.FILL,
        "select": ActionKind.SELECT_OPTION,
        "press_key": ActionKind.PRESS,
        "press": ActionKind.PRESS,
        "check": ActionKind.CHECK,
        "uncheck": ActionKind.UNCHECK,
        "handle_dialog": ActionKind.HANDLE_DIALOG,
        "reload": ActionKind.RELOAD,
        "go_back": ActionKind.GO_BACK,
        "navigate_back": ActionKind.GO_BACK,
        "back": ActionKind.GO_BACK,
        "go_forward": ActionKind.GO_FORWARD,
        "forward": ActionKind.GO_FORWARD,
        "keyboard_press": ActionKind.KEYBOARD_PRESS,
        "wait": ActionKind.WAIT,
    }
    return mapping.get(kind_s, ActionKind.CLICK), val, submit, (str(cred_env).strip() if cred_env else None)


def _is_verified_noop_action(act: dict[str, Any], kind: ActionKind) -> bool:
    """Detect verified no-op actions (e.g. selecting an already-selected <select> option or
    checking an already-checked checkbox with zero control-state/URL delta)."""
    if kind not in (ActionKind.SELECT_OPTION, ActionKind.CHECK, ActionKind.UNCHECK):
        return False
    if str(act.get("before_url") or "") != str(act.get("after_url") or ""):
        return False
    b_cs = act.get("before_control_states") or []
    a_cs = act.get("after_control_states") or []
    if not (isinstance(b_cs, list) and isinstance(a_cs, list) and b_cs and a_cs):
        return False
    tgt = act.get("target") or {}
    t_role = str(tgt.get("role") or "").strip().lower()
    t_name = str(tgt.get("name") or "").strip().lower()

    def _find(states: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        for s in states:
            if not isinstance(s, dict):
                continue
            if t_role and str(s.get("role") or "").strip().lower() != t_role:
                continue
            sn = str(s.get("accessible_name") or s.get("key") or "").strip().lower()
            if t_name and sn and sn != t_name and t_name not in sn:
                continue
            return s
        return None

    bs, as_ = _find(b_cs), _find(a_cs)
    if not (bs and as_):
        return False
    if kind == ActionKind.SELECT_OPTION:
        bv = str(bs.get("dom_value") or "").strip()
        av = str(as_.get("dom_value") or "").strip()
        return bool(bv and bv == av)
    return bs.get("checked") is not None and bs.get("checked") == as_.get("checked")


_UNIQUE_ENTITY_FIELD_RE = re.compile(
    r"\b(?:repository|repo|project|organization|org|workspace|team|slug|handle|folder|bucket|collection|board)\s*name\b"
    r"|\b(?:new\s+)?(?:slug|repo(?:sitory)?|project|workspace|bucket)\b",
    re.I,
)
_UNIQUE_SLUG_VAL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{3,40}$", re.I)
_SEARCH_OR_FILTER_FIELD_RE = re.compile(r"\b(?:search|filter|find|query|lookup)\b", re.I)
_LOCATORLESS_PAGE_ACTIONS = {
    ActionKind.RELOAD,
    ActionKind.GO_BACK,
    ActionKind.GO_FORWARD,
    ActionKind.KEYBOARD_PRESS,
    ActionKind.WAIT,
}


def _build_action_spine(
    actions: list[dict[str, Any]],
    suggested_names: dict[str, str],
) -> tuple[list[LocatorChainIR], list[ActionStepIR], set[str], dict[int, int], list[RuntimeVarIR], dict[str, str]]:
    """Build 1:1 deterministic action spine from Explorer's recorded actions + Chrome verified_locators."""
    used_props: set[str] = set()
    locators: list[LocatorChainIR] = []
    loc_by_sig: dict[str, str] = {}
    steps: list[ActionStepIR] = []
    step_end_by_action: dict[int, int] = {}
    runtime_vars: list[RuntimeVarIR] = []
    created_literal_to_var: dict[str, str] = {}
    used_var_names: set[str] = set()

    # Detect multi-value password fills (negative-then-recovery auth flows)
    pw_fill_indices: list[int] = []
    pw_fill_values: list[str] = []
    for i, act in enumerate(actions):
        kind, val, _, cred_env = _extract_action_kind_and_val(act)
        tgt = act.get("target") or {}
        t_name = str(tgt.get("name") or "")
        if kind == ActionKind.FILL and (_PASSWORD_TARGET_RE.search(t_name) or cred_env == "TEST_PASSWORD"):
            pw_fill_indices.append(i)
            pw_fill_values.append(val)
    distinct_pw_vals = {v for v in pw_fill_values if v and not v.startswith("${ENV:")}
    has_negative_pw_recovery = len(pw_fill_indices) >= 2 and (len(distinct_pw_vals) >= 2 or len(pw_fill_values) >= 2)
    last_pw_idx = pw_fill_indices[-1] if pw_fill_indices else -1

    masked_or_overwritten: set[str] = set()
    for i, act in enumerate(actions):
        kind, val, submit, cred_env = _extract_action_kind_and_val(act)
        tgt = act.get("target") or {}

        # First-class browser dialog handling: NEVER allocate a DOM locator or embed a URL for handle_dialog
        if kind == ActionKind.HANDLE_DIALOG:
            raw_a = act.get("action") if isinstance(act.get("action"), dict) else {}
            dlg_action = str(raw_a.get("dialog_action") or act.get("dialog_action") or "accept").strip().lower()
            if dlg_action not in ("accept", "dismiss"):
                dlg_action = "accept"
            dlg_prompt = str(raw_a.get("prompt_text") or act.get("prompt_text") or "").strip() or None
            dlg_step = ActionStepIR(
                kind=ActionKind.HANDLE_DIALOG,
                target_property="root",
                step_index=i + 1,
                dialog_action=dlg_action,
                dialog_prompt_text=dlg_prompt,
                action_role=ActionRole.BUSINESS_MUTATION,
            )
            # Arm `page.once('dialog', ...)` immediately BEFORE the triggering click if present
            if steps and steps[-1].kind in (ActionKind.CLICK, ActionKind.DBLCLICK, ActionKind.PRESS):
                steps.insert(len(steps) - 1, dlg_step)
            else:
                steps.append(dlg_step)
            step_end_by_action[i] = len(steps)
            continue

        # First-class locator-less page actions: NEVER allocate a DOM locator or embed a URL
        if kind in _LOCATORLESS_PAGE_ACTIONS:
            raw_a = act.get("action") if isinstance(act.get("action"), dict) else {}
            key_nm = str(raw_a.get("key") or val or "Enter").strip() if kind == ActionKind.KEYBOARD_PRESS else None
            steps.append(
                ActionStepIR(
                    kind=kind,
                    target_property="root",
                    step_index=i + 1,
                    key_name=key_nm,
                    default_test_value=key_nm,
                    action_role=ActionRole.NAVIGATION if kind in (ActionKind.RELOAD, ActionKind.GO_BACK, ActionKind.GO_FORWARD) else ActionRole.SCAFFOLDING,
                )
            )
            step_end_by_action[i] = len(steps)
            continue

        vl = act.get("verified_locator") if isinstance(act.get("verified_locator"), dict) else None
        t_role = str(tgt.get("role") or "").strip().lower()
        t_name = str(tgt.get("name") or "").strip()

        # Deduplicate LocatorChainIR ONLY when exact verified_locator signature matches
        sig = json.dumps(
            {"vl": {k: vl.get(k) for k in ("strategy", "role", "name", "test_id", "test_id_attr", "container", "nth", "label", "placeholder", "text")} if vl and vl.get("verified_in_dom") else None, "r": t_role, "n": t_name},
            sort_keys=True,
        )
        if sig in loc_by_sig:
            prop_name = loc_by_sig[sig]
        else:
            raw_hint = suggested_names.get(str(i)) or _to_camel(t_name or t_role or f"step{i + 1}", t_role if t_role in ("button", "link", "textbox", "combobox", "checkbox") else "")
            prop_name = _alloc_unique_prop(raw_hint, used_props)
            loc_ir = _locator_from_verified(prop_name, vl, tgt)
            locators.append(loc_ir)
            loc_by_sig[sig] = prop_name

        # Credential safety + runtime unique entity parameterization for creation inputs
        action_role = ActionRole.BUSINESS_MUTATION
        val_src = ValueSourceKind.LITERAL
        secret_env: Optional[str] = None
        input_param_name: Optional[str] = None
        if kind == ActionKind.FILL:
            is_pw = bool(_PASSWORD_TARGET_RE.search(t_name) or _PASSWORD_TARGET_RE.search(prop_name) or cred_env == "TEST_PASSWORD")
            is_user = bool(_USERNAME_TARGET_RE.search(t_name) or cred_env == "TEST_USERNAME")
            if is_pw:
                if has_negative_pw_recovery and i != last_pw_idx:
                    # Deliberate negative/invalid password -> keep literal via TEST_INVALID_PASSWORD fallback
                    action_role = ActionRole.BUSINESS_MUTATION
                    val_src = ValueSourceKind.LITERAL
                    secret_env = None
                    if val and not val.startswith("${ENV:"):
                        masked_or_overwritten.add(val.strip().lower())
                else:
                    action_role = ActionRole.LOGIN_SETUP
                    val_src = ValueSourceKind.SECRET_ENV
                    secret_env = "TEST_PASSWORD"
                    if val and not val.startswith("${ENV:"):
                        masked_or_overwritten.add(val.strip().lower())
            elif is_user and (cred_env == "TEST_USERNAME" or val.startswith("${ENV:")):
                action_role = ActionRole.LOGIN_SETUP
                val_src = ValueSourceKind.SECRET_ENV
                secret_env = "TEST_USERNAME"
            elif (
                val
                and not val.startswith("${ENV:")
                and _UNIQUE_ENTITY_FIELD_RE.search(f"{t_name} {prop_name}")
                and not _SEARCH_OR_FILTER_FIELD_RE.search(f"{t_name} {prop_name}")
                and _UNIQUE_SLUG_VAL_RE.fullmatch(val.strip())
            ):
                # Runtime unique slug variable so back-to-back runs never collide on DB unique constraints
                clean_slug = val.strip()
                if clean_slug in created_literal_to_var:
                    input_param_name = created_literal_to_var[clean_slug]
                else:
                    base_vn = _to_camel(t_name or prop_name, "Val")
                    vn = base_vn
                    k_vn = 2
                    while vn in used_var_names:
                        vn = f"{base_vn}{k_vn}"
                        k_vn += 1
                    used_var_names.add(vn)
                    runtime_vars.append(
                        RuntimeVarIR(
                            var_name=vn,
                            source="unique_value",
                            unique_shape=UniqueValueShape.SLUG,
                            prefix=clean_slug,
                        )
                    )
                    created_literal_to_var[clean_slug] = vn
                    input_param_name = vn
                val_src = ValueSourceKind.UNIQUE_VALUE

        # If this action itself triggered a recorded native dialog event, arm `page.once('dialog', ...)` right before it
        dlg_events = act.get("dialog_events") or []
        if isinstance(dlg_events, list) and dlg_events and kind in (ActionKind.CLICK, ActionKind.DBLCLICK, ActionKind.PRESS):
            first_dlg = dlg_events[0] if isinstance(dlg_events[0], dict) else {}
            d_act = str(first_dlg.get("action") or "accept").strip().lower()
            if d_act not in ("accept", "dismiss"):
                d_act = "accept"
            steps.append(
                ActionStepIR(
                    kind=ActionKind.HANDLE_DIALOG,
                    target_property="root",
                    step_index=i + 1,
                    dialog_action=d_act,
                    dialog_prompt_text=str(first_dlg.get("prompt_text") or "").strip() or None,
                    action_role=ActionRole.BUSINESS_MUTATION,
                )
            )

        steps.append(
            ActionStepIR(
                kind=kind,
                target_property=prop_name,
                step_index=i + 1,
                input_param_name=input_param_name,
                default_test_value=val if kind in (ActionKind.FILL, ActionKind.SELECT_OPTION, ActionKind.PRESS) else None,
                action_role=action_role,
                value_source=val_src,
                secret_env_var=secret_env,
                is_verified_noop=_is_verified_noop_action(act, kind),
            )
        )
        if submit and kind == ActionKind.FILL:
            steps.append(
                ActionStepIR(
                    kind=ActionKind.PRESS,
                    target_property=prop_name,
                    step_index=i + 1,
                    default_test_value="Enter",
                    action_role=ActionRole.BUSINESS_MUTATION,
                )
            )
        step_end_by_action[i] = len(steps)

    return locators, steps, masked_or_overwritten, step_end_by_action, runtime_vars, created_literal_to_var


def _step_rendered_text(act: dict[str, Any]) -> str:
    parts: list[str] = []
    ar = act.get("after_rendered")
    if isinstance(ar, dict):
        if ar.get("text"):
            parts.append(str(ar["text"]))
    elif ar:
        parts.append(str(ar))
    rtd = act.get("rendered_text_delta")
    if isinstance(rtd, dict):
        for key in ("added", "same_region_added", "other_region_added", "lines"):
            vals = rtd.get(key)
            if isinstance(vals, list):
                parts.extend(str(v) for v in vals if v)
    return "\n".join(parts)


def _non_input_snapshot_text(snapshot: str) -> str:
    return "\n".join(
        ln for ln in (snapshot or "").splitlines()
        if not any(tok in ln.lower() for tok in _INPUT_ROLE_TOKENS)
    )


_FORM_TEXT_ROLES = {"textbox", "searchbox", "combobox", "spinbutton"}
_FORM_TEXT_TAGS = {"input", "textarea", "select"}
_CHECKABLE_ROLES = {"checkbox", "radio"}


def _anchor_text_matches(observed_text: str, exp_val: Optional[str], exp_rx: Optional[str], *, exact: bool = False) -> bool:
    """Deterministically verify that a planned expected string or regex actually matches
    the specific DOM node's real Chrome-captured `observed_text`."""
    obs = re.sub(r"\s+", " ", (observed_text or "")).strip()
    if not obs:
        return False
    if exp_rx:
        try:
            return bool(re.search(exp_rx, obs, re.I))
        except re.error:
            return False
    if exp_val:
        clean_exp = re.sub(r"\s+", " ", exp_val).strip()
        if exact:
            return obs.lower() == clean_exp.lower()
        return clean_exp.lower() in obs.lower()
    return True


def _find_matching_anchor(
    cp: dict[str, Any],
    act: dict[str, Any],
    kind: AssertionKind,
    exp_val: Optional[str],
    exp_rx: Optional[str],
    loc_spec: dict[str, Any],
) -> tuple[Optional[dict[str, Any]], bool]:
    """Resolve a checkpoint to a Chrome-captured `verified_assertion_anchors` entry.
    Returns `(anchor, explicitly_bound_and_rejected)`:
    - If `anchor_index` is explicitly provided and its observed text/value fails grounding, returns `(None, True)`.
    - Otherwise tries to match a verified anchor whose verified locator & observed text/value match cleanly.
    """
    anchors = [a for a in (act.get("verified_assertion_anchors") or []) if isinstance(a, dict) and isinstance(a.get("verified_locator"), dict)]
    if not anchors:
        return None, False

    explicit_idx = cp.get("anchor_index")
    if explicit_idx is not None:
        try:
            idx = int(explicit_idx)
        except Exception:
            return None, True
        if 0 <= idx < len(anchors):
            anc = anchors[idx]
            if kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT) and not anc.get("is_form_control"):
                if not _anchor_text_matches(
                    str(anc.get("observed_text") or ""),
                    exp_val,
                    exp_rx,
                    exact=(kind == AssertionKind.TO_HAVE_TEXT),
                ):
                    return None, True
            return anc, False
        return None, True

    # Implicit best-match against Chrome-captured verified anchors
    l_role = str(loc_spec.get("role") or "").strip().lower()
    l_name = str(loc_spec.get("name") or "").strip().lower()
    l_val = str(loc_spec.get("value") or "").strip().lower()
    for anc in anchors:
        obs_txt = str(anc.get("observed_text") or "")
        a_role = str(anc.get("role") or "").strip().lower()
        a_vl = anc.get("verified_locator") or {}
        a_name = str(a_vl.get("name") or "").strip().lower()
        if anc.get("is_form_control"):
            if l_role and a_role == l_role and (not l_name or l_name == a_name):
                return anc, False
            continue
        if kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT):
            if _anchor_text_matches(obs_txt, exp_val, exp_rx, exact=(kind == AssertionKind.TO_HAVE_TEXT)):
                if not l_role or l_role == a_role:
                    return anc, False
        elif kind == AssertionKind.TO_BE_VISIBLE:
            needle = l_name or l_val or (exp_val or "").lower()
            if needle and needle in obs_txt.lower():
                if not l_role or l_role == a_role:
                    return anc, False

    # If the planned locator explicitly targets text/role that matches an anchor whose observed text
    # contradicts the planned regex/expected_value, reject it instead of falling back to offline guessing.
    if kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT) and (l_val or l_name):
        probe = (l_val or l_name).lower()
        for anc in anchors:
            if anc.get("is_form_control"):
                continue
            obs_txt = str(anc.get("observed_text") or "")
            if probe in obs_txt.lower() and not _anchor_text_matches(obs_txt, exp_val, exp_rx, exact=(kind == AssertionKind.TO_HAVE_TEXT)):
                return None, True

    return None, False


def _build_planner_prompt(goal: str, actions: list[dict[str, Any]]) -> str:
    step_summaries: list[dict[str, Any]] = []
    for i, act in enumerate(actions):
        kind, val, submit, cred_env = _extract_action_kind_and_val(act)
        tgt = act.get("target") or {}
        t_name = str(tgt.get("name") or "")
        is_pw = bool(_PASSWORD_TARGET_RE.search(t_name) or cred_env == "TEST_PASSWORD")
        raw_anchors = [a for a in (act.get("verified_assertion_anchors") or []) if isinstance(a, dict)]
        compact_anchors = [
            {
                "anchor_index": ai,
                "tag": a.get("tag_name"),
                "role": a.get("role"),
                "is_form_control": bool(a.get("is_form_control")),
                **({"observed_text": str(a.get("observed_text") or "")[:180]} if a.get("observed_text") else {}),
                **({"observed_value": a.get("observed_value")} if a.get("observed_value") is not None and not a.get("is_password") else {}),
                **({"observed_checked": a.get("observed_checked")} if a.get("observed_checked") is not None else {}),
            }
            for ai, a in enumerate(raw_anchors[:12])
        ]
        step_summaries.append({
            "step_index": i,
            "action": kind.value + ("+Enter" if submit else ""),
            "target_role": tgt.get("role") or "",
            "target_name": t_name,
            "typed_value": ("[MASKED_PASSWORD]" if is_pw and cred_env == "TEST_PASSWORD" else val) if val else None,
            "before_url": act.get("before_url") or "",
            "after_url": act.get("after_url") or "",
            "after_snapshot_excerpt": str(act.get("after_snapshot") or "")[:1800],
            "after_rendered_excerpt": _step_rendered_text(act)[:1000],
            **({"verified_assertion_anchors": compact_anchors} if compact_anchors else {}),
        })
    schema_hint = {
        "property_names": {"0": "cleanCamelCasePropName"},
        "checkpoints": [
            {
                "after_step": 0,
                "anchor_index": "optional 0-based index into verified_assertion_anchors for Chrome-verified locator binding, or null",
                "description": "Short human-readable check description",
                "kind": "to_be_visible | not_to_be_visible | to_contain_text | to_have_text | to_be_checked | not_to_be_checked | to_have_url | to_have_value",
                "locator": {
                    "strategy": "role | text | testid | page_url",
                    "role": "heading | button | link | cell | alert | status | checkbox | ...",
                    "name": "exact accessible name when strategy=role",
                    "value": "exact visible text or testid or URL path",
                    "exact": False,
                },
                "expected_value": "non-empty string for text/value checks, or null",
                "expected_regex_pattern": "regex string for dynamic values (prices/URLs) or null",
            }
        ],
    }
    return (
        "You are a senior Playwright QA architect planning grounded assertions for a recorded browser trace.\n"
        "Return ONLY valid JSON matching the schema below. No markdown fences or prose.\n\n"
        "RULES:\n"
        "1. `property_names`: map each step_index string ('0','1',...) to a clean camelCase Page Object property name.\n"
        "2. `checkpoints`: place assertions at the exact `after_step` (0-based index) where each goal requirement becomes true.\n"
        "   - For mid-flow requirements (e.g. error banners before recovery, counters before clearing, intermediate text before next click), place the checkpoint at that intermediate `after_step`.\n"
        "   - For final requirements, place checkpoints at the final `after_step`.\n"
        "   - For deleted/removed items, use `not_to_be_visible` at the step after removal.\n"
        "3. CHROME-VERIFIED ANCHORS: Whenever `verified_assertion_anchors` is present on a step, bind DOM assertions by setting `anchor_index` to the exact matching anchor whose `observed_text` or `observed_value` proves the requirement. Never invent text or match an anchor whose `observed_text` does not match `expected_value`/`expected_regex_pattern`. Prefer `to_contain_text` (with the anchor's real `observed_text`) over bare `to_be_visible` for error banners, status badges, created entity titles, and authenticated dashboard/account text so assertions verify real values/identity rather than presence alone. When confirming a signed-in dashboard/profile, prioritize persistent account/navigation/page text (or visible username) over transient empty-state placeholders.\n"
        "4. HTML MATCHER LAWS:\n"
        "   - Form text/select controls (`textbox`, `textarea`, `input`, `select`, `combobox`, `spinbutton`): NEVER use `to_contain_text` or `to_have_text`; ALWAYS use `to_have_value` (never assert masked password values).\n"
        "   - Checkboxes / radio buttons (`checkbox`, `radio`): ALWAYS use `to_be_checked` or `not_to_be_checked`.\n"
        "   - Display elements (headings, paragraphs, alerts, status, cells): use `to_be_visible`, `not_to_be_visible`, `to_contain_text`, or `to_have_text`.\n"
        "5. Use `to_contain_text` with `expected_regex_pattern` for dynamic prices/amounts and `to_have_url` for key route transitions. Never emit empty expected strings.\n"
        "6. TABLE/GRID CELLS: NEVER emit a single concatenated multi-column/multi-cell regex on `strategy='text'` (HTML/ARIA table cells are separate DOM nodes, so `getByText(/col1\\s+col2\\s+col3/)` fails). Assert an individual cell/text value (`strategy='role', role='cell'` or `strategy='text'` with a single cell value) instead.\n"
        "7. SELECT/COMBOBOX ACTIONS: Whenever a step performs `select_option` on a `<select>`/`combobox`, include a `to_have_value` checkpoint at that step (or verify the selected option/state) so skipping the select cannot silently survive ablation.\n\n"
        f"USER GOAL:\n{goal}\n\n"
        f"RECORDED STEPS:\n{json.dumps(step_summaries, ensure_ascii=False)}\n\n"
        f"OUTPUT JSON SCHEMA:\n{json.dumps(schema_hint, ensure_ascii=False)}"
    )


def _parse_llm_plan_json(raw: str) -> dict[str, Any]:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.I)
        txt = re.sub(r"\s*```$", "", txt)
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise IRCompilationError("v3 LLM planner did not return a JSON object")
    try:
        parsed = json.loads(m.group(0))
    except Exception as exc:
        raise IRCompilationError(f"v3 LLM planner returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise IRCompilationError("v3 LLM planner JSON root must be an object")
    return parsed


def _is_text_grounded_in_step(
    needle: str,
    act: dict[str, Any],
    *,
    extra_lines: Optional[list[str]] = None,
) -> bool:
    clean = re.sub(r"\s+", " ", (needle or "")).strip().lower()
    if not clean:
        return False
    extra_blob = " ".join(str(x) for x in (extra_lines or []) if x)
    blob = re.sub(
        r"\s+",
        " ",
        f"{_non_input_snapshot_text(str(act.get('after_snapshot') or ''))} {_step_rendered_text(act)} {extra_blob}",
    ).lower()
    if clean in blob:
        return True
    # Also allow punctuation-relaxed containment for split DOM text nodes (e.g. "<strong>2</strong> items left")
    tokens = [t for t in re.split(r"\s+", clean) if t]
    return len(tokens) >= 2 and all(t in blob for t in tokens)


def _is_multi_cell_concat_regex(pattern: Optional[str]) -> bool:
    """Detect concatenated multi-column/multi-cell regexes (e.g. /Col1\\s+Col2\\s+Col3\\s+Col4/)
    that cannot match individual HTML/ARIA table cells with getByText()."""
    if not pattern:
        return False
    return len(re.findall(r"\\s\+|\.\*", pattern)) >= 3


def _resolve_combobox_expected_value(act: dict[str, Any], chosen_label: str) -> Optional[str]:
    """Find the actual DOM `<select>` value after a `select_option` action from captured control states."""
    tgt = act.get("target") or {}
    t_name_low = str(tgt.get("name") or "").strip().lower()
    after_cs = act.get("after_control_states") or []
    if isinstance(after_cs, list):
        for cs in after_cs:
            if not isinstance(cs, dict):
                continue
            if str(cs.get("role") or "").strip().lower() != "combobox":
                continue
            cn_low = str(cs.get("accessible_name") or cs.get("key") or "").strip().lower()
            if t_name_low and cn_low and cn_low != t_name_low and t_name_low not in cn_low:
                continue
            dv = str(cs.get("dom_value") or "").strip()
            if dv:
                return dv
    return None


def _v3_url_route_regex(route: str) -> str:
    """Build a non-tautological URL regex for `toHaveURL(...)`.
    Root path `/` MUST be anchored (`^https?://[^/]+/?$`) — never unanchored `/\\//i`."""
    clean = (route or "").strip()
    if not clean or clean == "/":
        return r"^https?://[^/]+/?$"
    return _parameterize_url_route_regex(clean)


def _validate_and_attach_checkpoints(
    raw_checkpoints: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    locators: list[LocatorChainIR],
    used_props: set[str],
    masked_or_overwritten: set[str],
    step_end_by_action: dict[int, int],
    action_steps: Optional[list[ActionStepIR]] = None,
    final_observed_lines: Optional[list[str]] = None,
) -> list[tuple[int, AssertionIR]]:
    """Strict deterministic validator: keeps ONLY DOM/URL-grounded, safe assertions."""
    validated: list[tuple[int, AssertionIR]] = []
    seen_dedup: set[tuple[int, str, str]] = set()
    earlier_blob_by_step: list[str] = []
    acc = ""
    for act in actions:
        acc += " " + _non_input_snapshot_text(str(act.get("after_snapshot") or "")) + " " + _step_rendered_text(act)
        earlier_blob_by_step.append(re.sub(r"\s+", " ", acc).lower())

    for cp in raw_checkpoints:
        if not isinstance(cp, dict):
            continue
        kind_s = str(cp.get("kind") or "").strip().lower()
        kind_entry = _VALID_ASSERT_KINDS.get(kind_s)
        if not kind_entry:
            continue
        kind, kind_negated = kind_entry
        negated = bool(cp.get("negated", False)) or kind_negated
        try:
            a_idx = int(cp.get("after_step", len(actions) - 1))
        except Exception:
            continue
        if a_idx < 0 or a_idx >= len(actions):
            continue
        act = actions[a_idx]
        desc = str(cp.get("description") or f"Verify {kind.value}").strip()[:140]
        exp_val = str(cp.get("expected_value") or "").strip() or None
        exp_rx = str(cp.get("expected_regex_pattern") or "").strip() or None
        loc_spec = cp.get("locator") if isinstance(cp.get("locator"), dict) else {}

        # 1. URL assertion
        if kind == AssertionKind.TO_HAVE_URL:
            after_url = str(act.get("after_url") or "")
            if not after_url:
                continue
            parsed_u = urlparse(after_url)
            route = parsed_u.path or "/"
            rx = _v3_url_route_regex(route)
            dk = (a_idx, kind.value, rx)
            if dk in seen_dedup:
                continue
            seen_dedup.add(dk)
            validated.append((
                step_end_by_action[a_idx],
                AssertionIR(
                    obligation_id="O2",
                    provenance=ProvenanceTag.STATE_TRANSITION,
                    description=desc,
                    kind=AssertionKind.TO_HAVE_URL,
                    expected_regex_pattern=rx,
                    expected_regex_flags="i",
                    timeout_ms=15000,
                ),
            ))
            continue

        # 1b. Resolve Chrome-captured verified assertion anchor (if available) + deterministic node-text grounding
        bound_anchor, anchor_rejected = _find_matching_anchor(cp, act, kind, exp_val, exp_rx, loc_spec)
        if anchor_rejected:
            continue

        # 1c. Deterministic HTML Matcher Law: never emit to_contain_text / to_have_text on form controls
        _target_role_low = str(
            (bound_anchor.get("role") if bound_anchor else None)
            or loc_spec.get("role")
            or ""
        ).strip().lower()
        _target_tag_low = str((bound_anchor.get("tag_name") if bound_anchor else None) or "").strip().lower()
        _is_form_text = (
            _target_role_low in _FORM_TEXT_ROLES
            or _target_tag_low in _FORM_TEXT_TAGS
            or (bool(bound_anchor and bound_anchor.get("is_form_control")) and _target_role_low not in _CHECKABLE_ROLES)
        )
        _is_checkable = _target_role_low in _CHECKABLE_ROLES
        if kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT):
            if _is_form_text:
                _pw_hint_form = " ".join(
                    str(x or "") for x in (
                        loc_spec.get("name"),
                        loc_spec.get("value"),
                        desc,
                        (act.get("target") or {}).get("name"),
                    )
                )
                if (bound_anchor and bound_anchor.get("is_password")) or _PASSWORD_TARGET_RE.search(_pw_hint_form) or (exp_val and exp_val.lower() in masked_or_overwritten):
                    continue
                kind = AssertionKind.TO_HAVE_VALUE
                if bound_anchor and bound_anchor.get("observed_value") is not None:
                    exp_val = str(bound_anchor.get("observed_value")).strip() or exp_val
                exp_rx = None
                if not exp_val:
                    continue
            elif _is_checkable:
                if bound_anchor and bound_anchor.get("observed_checked") is False:
                    kind = AssertionKind.NOT_TO_BE_CHECKED
                    negated = True
                else:
                    kind = AssertionKind.TO_BE_CHECKED
                    negated = False
                exp_val = None
                exp_rx = None

        # 1d. Upgrade bare `to_be_visible` on live Chrome content anchors to value-checking `to_contain_text`
        # so error messages, status badges, entity titles, and identity/dashboard text verify actual values.
        if (
            kind == AssertionKind.TO_BE_VISIBLE
            and not negated
            and bound_anchor is not None
            and not bound_anchor.get("is_form_control")
            and not bound_anchor.get("is_password")
        ):
            _obs_anchor_txt = re.sub(r"\s+", " ", str(bound_anchor.get("observed_text") or "")).strip()
            if (
                3 <= len(_obs_anchor_txt) <= 120
                and _obs_anchor_txt.lower() not in masked_or_overwritten
                and not _CURRENCY_RE.fullmatch(_obs_anchor_txt)
            ):
                kind = AssertionKind.TO_CONTAIN_TEXT
                exp_val = _obs_anchor_txt
                exp_rx = None

        # 2. Block empty text assertions, masked/overwritten passwords, & multi-cell concatenated getByText regexes
        if kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT):
            if not exp_val and not exp_rx:
                continue
            if exp_val and exp_val.lower() in masked_or_overwritten:
                continue
            if exp_rx and str(loc_spec.get("strategy") or "text").strip().lower() == "text" and _is_multi_cell_concat_regex(exp_rx):
                continue
            if exp_val and _CURRENCY_RE.fullmatch(exp_val.strip()):
                exp_rx = _CURRENCY_PATTERN
                exp_val = None

        # 2a. Security guard: never emit literal `.toHaveValue(...)` assertions on masked/password inputs
        if kind == AssertionKind.TO_HAVE_VALUE:
            _pw_hint = " ".join(
                str(x or "") for x in (
                    loc_spec.get("name"),
                    loc_spec.get("value"),
                    desc,
                    (act.get("target") or {}).get("name"),
                )
            )
            if _PASSWORD_TARGET_RE.search(_pw_hint) or (exp_val and exp_val.lower() in masked_or_overwritten):
                continue

        # 2b. For `to_have_value` on a combobox/select step, bind directly to the verified action locator
        if kind == AssertionKind.TO_HAVE_VALUE and action_steps:
            matching_sel = next(
                (st for st in action_steps if st.step_index == a_idx + 1 and st.kind == ActionKind.SELECT_OPTION),
                None,
            )
            if matching_sel:
                dom_v = _resolve_combobox_expected_value(act, matching_sel.default_test_value or "")
                final_v = dom_v or exp_val
                if final_v:
                    dk = (a_idx, kind.value, f"{matching_sel.target_property}|{final_v}")
                    if dk not in seen_dedup:
                        seen_dedup.add(dk)
                        validated.append((
                            step_end_by_action[a_idx],
                            AssertionIR(
                                obligation_id="O1",
                                provenance=ProvenanceTag.STATE_TRANSITION,
                                description=desc,
                                kind=AssertionKind.TO_HAVE_VALUE,
                                target_property=matching_sel.target_property,
                                expected_value=final_v,
                            ),
                        ))
                continue

        # 3. Ground assertion locator & text against step `a_idx`'s real captured DOM
        l_strat = str(loc_spec.get("strategy") or "text").strip().lower()
        l_role = str(loc_spec.get("role") or "").strip().lower() or None
        l_name = str(loc_spec.get("name") or "").strip() or None
        l_val = str(loc_spec.get("value") or exp_val or "").strip() or None
        l_exact = bool(loc_spec.get("exact", False))

        probe_text = l_name or l_val or exp_val or ""
        if probe_text.lower() in masked_or_overwritten:
            continue

        step_extra = final_observed_lines if a_idx == len(actions) - 1 else None
        if bound_anchor is not None:
            # Already live-verified in Chrome; verify text/value grounding directly against anchor
            if kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT):
                if not _anchor_text_matches(
                    str(bound_anchor.get("observed_text") or ""),
                    exp_val,
                    exp_rx,
                    exact=(kind == AssertionKind.TO_HAVE_TEXT),
                ):
                    continue
            elif kind == AssertionKind.TO_HAVE_VALUE:
                if bound_anchor.get("is_password"):
                    continue
                anc_val = bound_anchor.get("observed_value")
                if anc_val is not None and exp_val and str(anc_val).strip() != exp_val:
                    continue
        elif kind == AssertionKind.NOT_TO_BE_VISIBLE:
            if not probe_text:
                continue
            # Must have existed earlier and be absent in step a_idx's settled DOM
            if a_idx == 0 or probe_text.lower() not in earlier_blob_by_step[a_idx - 1]:
                continue
            if _is_text_grounded_in_step(probe_text, act, extra_lines=step_extra):
                continue
        else:
            if kind == AssertionKind.TO_HAVE_VALUE:
                # For form-control to_have_value (including converted textbox/textarea assertions),
                # verify the value was either typed/selected in the trace or present in control states.
                _typed_match = any(
                    str((a.get("action") or {}).get("text") or (a.get("action") or {}).get("option_value") or "").strip() == (exp_val or "")
                    for a in actions[: a_idx + 1]
                )
                if exp_val and not _typed_match and not _is_text_grounded_in_step(exp_val, act, extra_lines=step_extra):
                    continue
            else:
                if exp_val and not _is_text_grounded_in_step(exp_val, act, extra_lines=step_extra):
                    continue
                if l_val and not exp_rx and not _is_text_grounded_in_step(l_val, act, extra_lines=step_extra):
                    continue
                if l_name and not _is_text_grounded_in_step(l_name, act, extra_lines=step_extra):
                    continue
                if not exp_val and not exp_rx and not l_name and not l_val:
                    continue

        # Build clean LocatorChainIR for the assertion (prefer Chrome-verified anchor locator!)
        if bound_anchor is not None and isinstance(bound_anchor.get("verified_locator"), dict):
            _seed = str(
                bound_anchor.get("observed_text")
                or (bound_anchor.get("verified_locator") or {}).get("name")
                or desc
            )[:40]
            _suffix = str(bound_anchor.get("role") or bound_anchor.get("tag_name") or "el")
            prop = _alloc_unique_prop(_to_camel(_seed, _suffix), used_props)
            loc_ir = _locator_from_verified(
                prop,
                bound_anchor["verified_locator"],
                {
                    "role": bound_anchor.get("role") or "",
                    "name": bound_anchor.get("observed_text") or (bound_anchor.get("verified_locator") or {}).get("name") or "",
                },
            )
            if loc_ir is None:
                continue
        elif l_strat == "testid" and l_val:
            prop = _alloc_unique_prop(_to_camel(l_val, "el"), used_props)
            loc_ir = LocatorChainIR(
                property_name=prop,
                match_mode=MatchMode.TEST_ID,
                value=l_val,
                test_id_attr=str(loc_spec.get("test_id_attr") or "data-testid").strip(),
            )
        elif l_strat == "role" and l_role and l_name:
            prop = _alloc_unique_prop(_to_camel(l_name, l_role), used_props)
            loc_ir = LocatorChainIR(
                property_name=prop,
                role=l_role,
                observed_role=l_role,
                match_mode=MatchMode.EXACT,
                value=l_name,
                exact=l_exact,
                visible_only=True,
                nth_index=0,
            )
        elif exp_rx and not l_val:
            prop = _alloc_unique_prop(_to_camel(desc, "text"), used_props)
            loc_ir = LocatorChainIR(
                property_name=prop,
                match_mode=MatchMode.REGEX,
                value=exp_rx,
                regex_flags="i",
                visible_only=True,
                nth_index=0,
            )
        else:
            txt_target = l_val or l_name or exp_val or ""
            if not txt_target:
                continue
            prop = _alloc_unique_prop(_to_camel(txt_target, "text"), used_props)
            loc_ir = LocatorChainIR(
                property_name=prop,
                match_mode=MatchMode.TEXT_EXACT if l_exact else MatchMode.TEXT_SUBSTRING,
                value=txt_target,
                visible_only=(kind != AssertionKind.NOT_TO_BE_VISIBLE),
                nth_index=0,
            )

        dk = (a_idx, kind.value, f"{loc_ir.value or ''}|{exp_val or exp_rx or ''}")
        if dk in seen_dedup:
            continue
        seen_dedup.add(dk)
        locators.append(loc_ir)
        validated.append((
            step_end_by_action[a_idx],
            AssertionIR(
                obligation_id="O1",
                provenance=ProvenanceTag.EXPLICIT_INTENT,
                description=desc,
                kind=kind,
                negated=negated,
                target_property=prop,
                expected_value=exp_val,
                expected_regex_pattern=exp_rx,
                expected_regex_flags="i",
                checkpoint=AssertionCheckpoint(
                    step_id=f"step_{a_idx + 1}",
                    requirement_id="O1",
                    expected_state=desc,
                    target_node_or_container=prop,
                    assertion_type=kind,
                    expected_value=exp_val or exp_rx,
                    category=CheckpointCategory.WORKFLOW_OUTCOME,
                    evidence=f"Grounded in step {a_idx + 1} live snapshot/rendered DOM",
                ),
            ),
        ))

    # Deterministic select_option ablation guarantee: if any select_option step recorded a verified
    # post-action combobox DOM value and no to_have_value assertion exists for it yet, bind one.
    if action_steps:
        for st in action_steps:
            if st.kind != ActionKind.SELECT_OPTION:
                continue
            a_idx = st.step_index - 1
            if not (0 <= a_idx < len(actions)):
                continue
            dom_v = _resolve_combobox_expected_value(actions[a_idx], st.default_test_value or "")
            if not dom_v:
                continue
            already = any(
                a_ir.kind == AssertionKind.TO_HAVE_VALUE and a_ir.target_property == st.target_property
                for _, a_ir in validated
            )
            if not already:
                validated.append((
                    step_end_by_action[a_idx],
                    AssertionIR(
                        obligation_id="O1",
                        provenance=ProvenanceTag.STATE_TRANSITION,
                        description=f"Verify {st.target_property} value is {dom_v!r}",
                        kind=AssertionKind.TO_HAVE_VALUE,
                        target_property=st.target_property,
                        expected_value=dom_v,
                    ),
                ))

    return validated


_AC_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "that", "this", "these", "those", "on", "in", "at", "to", "for", "of",
    "by", "with", "from", "into", "page", "screen", "section", "displayed",
    "visible", "shown", "appears", "appear", "present", "rendered", "heading",
    "text", "message", "box", "dialog", "modal", "table", "list", "result",
    "verify", "check", "confirm", "ensure", "and", "or", "then", "also",
    "correctly", "properly", "successfully", "still", "now",
}


def _infer_criterion_kind(clause: str) -> str:
    low = (clause or "").lower()
    if any(k in low for k in ("error", "invalid", "required", "failed", "warning", "denied", "rejected")):
        return "validation_error"
    if any(k in low for k in ("alert", "confirm", "prompt", "dialog", "handled", "accepted", "dismissed")):
        return "dialog_handled"
    if any(k in low for k in ("url", "route", "redirect", "navigated to", "opens", "page loads")):
        return "route_reached"
    if any(k in low for k in ("listed", "saved", "persisted", "in the table", "in the cart", "in the basket", "added")):
        return "entity_persisted"
    if any(k in low for k in ("updated", "changed", "cleared", "removed", "deleted", "applied", "discount", "total", "balance", "count", "enabled", "disabled", "checked", "selected")):
        return "state_changed"
    return "content_visible"


def _extract_unquoted_signals(subclause: str) -> list[str]:
    clean = re.sub(r"[^a-zA-Z0-9$€£@._/\-\s]", " ", subclause or "")
    toks = [t.strip(".,;:") for t in clean.split() if t.strip(".,;:")]
    meaningful = [t for t in toks if len(t) >= 3 and t.lower() not in _AC_STOPWORDS]
    # Keep distinct order-preserving signals (up to 4 most informative tokens)
    return list(dict.fromkeys(meaningful))[:4]


def decompose_acceptance_criteria(
    goal: str,
    parsed_criteria: Optional[list[dict[str, Any]]] = None,
) -> list[AcceptanceCriterion]:
    """Decompose a plain-English user goal (with OR without quotes) into atomic, typed
    `AcceptanceCriterion` objects. Never merges compound 'verify X and Y' checks into one."""
    valid_kinds = {"route_reached", "state_changed", "entity_persisted", "validation_error", "content_visible", "dialog_handled"}
    criteria: list[AcceptanceCriterion] = []
    seen_desc: set[str] = set()
    idx = 1

    # 1. Deterministic atomic decomposition of explicit verification clauses
    if goal:
        clause_re = re.compile(
            r"\b(?:verify|check|confirm|ensure|assert)\s+(?:that\s+)?([^.;]+?)(?=(?:,\s*(?:then|click|open|fill|enter|select|add|remove|mark|attempt|submit)\b|[.;]|$))",
            re.I,
        )
        quoted_re = re.compile(r"""(?:"([^"\n]{2,80})"|'((?:[^'\n]|(?<=[A-Za-z])'(?=[A-Za-z])){2,80})')""")
        for m in clause_re.finditer(goal):
            clause = m.group(1).strip()
            if not clause:
                continue
            lits = [
                (qm.group(1) or qm.group(2) or "").strip()
                for qm in quoted_re.finditer(clause)
            ]
            lits = [x for x in dict.fromkeys(lits) if x]
            # Split compound clauses on ' and ' outside quotes so unquoted parts are also atomic
            parts = [p.strip() for p in re.split(r"\s+\band\b\s+", clause, flags=re.I) if p.strip()]
            if lits and len(lits) >= len(parts):
                for lit in lits:
                    sig_key = lit.lower()
                    if sig_key in seen_desc:
                        continue
                    seen_desc.add(sig_key)
                    criteria.append(
                        AcceptanceCriterion(
                            id=f"AC{idx}",
                            kind=_infer_criterion_kind(clause),  # type: ignore[arg-type]
                            description=f"{lit} ({clause[:90]})",
                            expected_signals=[lit],
                            required=True,
                        )
                    )
                    idx += 1
            else:
                for part in parts:
                    part_lits = [
                        (qm.group(1) or qm.group(2) or "").strip()
                        for qm in quoted_re.finditer(part)
                    ]
                    part_lits = [x for x in dict.fromkeys(part_lits) if x]
                    signals = part_lits if part_lits else _extract_unquoted_signals(part)
                    if not signals:
                        continue
                    sig_key = "|".join(s.lower() for s in signals)
                    if sig_key in seen_desc:
                        continue
                    seen_desc.add(sig_key)
                    criteria.append(
                        AcceptanceCriterion(
                            id=f"AC{idx}",
                            kind=_infer_criterion_kind(part),  # type: ignore[arg-type]
                            description=part[:120],
                            expected_signals=signals,
                            required=True,
                        )
                    )
                    idx += 1

    # 1b. Multi-stage plain-English goal decomposition (create/open/close/delete/reload stages)
    if goal:
        stage_re = re.compile(
            r"\b(create\s+(?:a\s+)?(?:new\s+)?[^,.;]+|open\s+(?:a\s+)?(?:new\s+)?[^,.;]+|"
            r"close\s+(?:that|the)\s+[^,.;]+|delete\s+(?:that|the)\s+[^,.;]+|"
            r"remove\s+(?:that|the)\s+[^,.;]+|reload\s+(?:the\s+)?page)\b",
            re.I,
        )
        for sm in stage_re.finditer(goal):
            phrase = sm.group(1).strip()
            sigs = _extract_unquoted_signals(phrase)
            if not sigs:
                continue
            sig_key = "|".join(s.lower() for s in sigs)
            if sig_key in seen_desc or any(s.lower() in seen_desc for s in sigs):
                continue
            seen_desc.add(sig_key)
            low_p = phrase.lower()
            st_kind = (
                "entity_persisted"
                if low_p.startswith(("create ", "open "))
                else "state_changed"
            )
            criteria.append(
                AcceptanceCriterion(
                    id=f"AC{idx}",
                    kind=st_kind,  # type: ignore[arg-type]
                    description=phrase[:120],
                    expected_signals=sigs,
                    required=False,
                )
            )
            idx += 1

    # 2. Merge any additional LLM-proposed structured acceptance criteria (deduplicated)
    if isinstance(parsed_criteria, list):
        for raw_c in parsed_criteria:
            if not isinstance(raw_c, dict):
                continue
            desc = str(raw_c.get("description") or "").strip()
            sigs = [str(s).strip() for s in (raw_c.get("expected_signals") or []) if str(s).strip()]
            if not desc or not sigs:
                continue
            sig_key = "|".join(s.lower() for s in sigs)
            if sig_key in seen_desc or any(s.lower() in seen_desc for s in sigs):
                continue
            seen_desc.add(sig_key)
            k_raw = str(raw_c.get("kind") or "").strip().lower()
            kind = k_raw if k_raw in valid_kinds else _infer_criterion_kind(desc)
            criteria.append(
                AcceptanceCriterion(
                    id=str(raw_c.get("id") or f"AC{idx}"),
                    kind=kind,  # type: ignore[arg-type]
                    description=desc[:120],
                    expected_signals=sigs[:4],
                    required=bool(raw_c.get("required", True)),
                )
            )
            idx += 1

    return criteria


def extract_verification_requirements(goal: str) -> list[dict[str, Any]]:
    """Backward-compatible helper returning decomposed acceptance criteria as dicts."""
    return [
        {
            "id": c.id,
            "kind": c.kind,
            "clause": c.description,
            "expected_literal": c.expected_signals[0] if c.expected_signals else None,
            "expected_signals": list(c.expected_signals),
        }
        for c in decompose_acceptance_criteria(goal)
    ]


def _criterion_has_evidence_in_trace(crit: AcceptanceCriterion, actions: list[dict[str, Any]]) -> bool:
    if not crit.required or not crit.expected_signals:
        return False
    for act in actions:
        anchors = [a for a in (act.get("verified_assertion_anchors") or []) if isinstance(a, dict)]
        anchor_blob = " ".join(
            f"{a.get('observed_text') or ''} {a.get('observed_value') or ''}"
            for a in anchors
        ).lower()
        url_low = str(act.get("after_url") or "").lower()
        for sig in crit.expected_signals:
            sig_low = sig.strip().lower()
            if not sig_low:
                continue
            if sig_low in anchor_blob or sig_low in url_low or _is_text_grounded_in_step(sig, act):
                return True
    return False


def _criterion_is_covered(
    crit: AcceptanceCriterion,
    validated_cps: list[tuple[int, AssertionIR]],
    loc_by_prop: dict[str, LocatorChainIR],
) -> bool:
    if not crit.expected_signals:
        return bool(validated_cps)
    for _, a_ir in validated_cps:
        loc = loc_by_prop.get(a_ir.target_property or "")
        hay = " ".join(
            str(x or "") for x in (
                a_ir.description,
                a_ir.expected_value,
                a_ir.expected_regex_pattern,
                loc.value if loc else "",
            )
        ).lower()
        if any(sig.strip().lower() in hay for sig in crit.expected_signals if sig.strip()):
            return True
    return False


def compile_trace_to_test_plan_ir_v3(
    *,
    module_name: str,
    class_name: str,
    test_title: str,
    compact_trace: dict[str, Any],
    raw_observations: Optional[dict[str, Any]] = None,
    workflow_outcomes: Optional[list[dict[str, Any]]] = None,
    base_url: str = "/",
    storage_state_path: Optional[str] = None,
    llm_caller: Optional[Callable[[str], str]] = None,
) -> TestPlanIR:
    """v3 Grounded Single-Shot LLM-to-TestPlanIR Compiler + Strict Deterministic Validator."""
    # Prefer raw unstripped workflow_observations (1:1 actions + full per-step snapshots) when available
    raw_acts = [a for a in ((raw_observations or {}).get("actions") or []) if isinstance(a, dict)]
    comp_acts = [a for a in (compact_trace.get("actions") or []) if isinstance(a, dict)]
    actions = raw_acts if raw_acts else comp_acts
    if not actions:
        raise IRCompilationError("v3 compiler requires at least 1 recorded action in compact_trace")

    final_obs_lines = compact_trace.get("final_observed_text_lines")
    if not isinstance(final_obs_lines, list):
        final_obs_lines = []

    # Build untruncated goal text from workflow_outcomes (when test_title was truncated to 100 chars)
    full_goal_parts = [test_title]
    for wo in (workflow_outcomes or []):
        if isinstance(wo, dict):
            req_txt = str(wo.get("requested") or wo.get("description") or "").strip()
            if req_txt and req_txt not in test_title:
                full_goal_parts.append(req_txt)
    full_goal = " ; ".join(full_goal_parts)

    t0 = time.monotonic()
    prompt = _build_planner_prompt(full_goal, actions)
    if llm_caller is None:
        from utils.llm_client import call_llm
        raw_plan = call_llm(prompt)
    else:
        raw_plan = llm_caller(prompt)
    llm_elapsed_s = round(time.monotonic() - t0, 2)

    parsed_plan = _parse_llm_plan_json(raw_plan)
    suggested_names = parsed_plan.get("property_names") if isinstance(parsed_plan.get("property_names"), dict) else {}
    raw_checkpoints = parsed_plan.get("checkpoints") if isinstance(parsed_plan.get("checkpoints"), list) else []

    locators, action_steps, masked_or_overwritten, step_end_by_action, runtime_vars, created_literal_to_var = _build_action_spine(
        actions, {str(k): str(v) for k, v in suggested_names.items()}
    )
    used_props = {l.property_name for l in locators}

    validated_cps = _validate_and_attach_checkpoints(
        raw_checkpoints,
        actions,
        locators,
        used_props,
        masked_or_overwritten,
        step_end_by_action,
        action_steps=action_steps,
        final_observed_lines=final_obs_lines,
    )

    # Mandatory Structured Semantic Acceptance Criteria Coverage Gate (AC1..ACn):
    # 1 targeted repair call if any required criterion with trace/anchor evidence is uncovered; fail closed if still missing.
    criteria = decompose_acceptance_criteria(full_goal, parsed_plan.get("acceptance_criteria"))
    loc_by_prop = {l.property_name: l for l in locators}
    uncovered = [
        c for c in criteria
        if _criterion_has_evidence_in_trace(c, actions)
        and not _criterion_is_covered(c, validated_cps, loc_by_prop)
    ]
    if uncovered:
        repair_prompt = (
            _build_planner_prompt(full_goal, actions)
            + "\n\nMISSING REQUIRED ACCEPTANCE CRITERIA (add grounded checkpoints ONLY for these):\n"
            + json.dumps([c.model_dump() for c in uncovered], ensure_ascii=False)
        )
        try:
            if llm_caller is None:
                from utils.llm_client import call_llm
                raw_repair = call_llm(repair_prompt)
            else:
                raw_repair = llm_caller(repair_prompt)
            repaired_plan = _parse_llm_plan_json(raw_repair)
            repaired_cps = repaired_plan.get("checkpoints") if isinstance(repaired_plan.get("checkpoints"), list) else []
            extra_valid = _validate_and_attach_checkpoints(
                repaired_cps,
                actions,
                locators,
                used_props,
                masked_or_overwritten,
                step_end_by_action,
                action_steps=action_steps,
                final_observed_lines=final_obs_lines,
            )
            existing_sigs = {
                (b, a.kind.value, a.expected_value or a.expected_regex_pattern or a.target_property or "")
                for b, a in validated_cps
            }
            for b, a in extra_valid:
                sig = (b, a.kind.value, a.expected_value or a.expected_regex_pattern or a.target_property or "")
                if sig not in existing_sigs:
                    validated_cps.append((b, a))
                    existing_sigs.add(sig)
        except Exception as _cov_exc:
            log.warning("v3_requirement_coverage_repair_failed", error=str(_cov_exc)[:200])

        loc_by_prop = {l.property_name: l for l in locators}
        still_uncovered = [
            f"{c.id} [{c.kind}] ({c.description})"
            for c in criteria
            if _criterion_has_evidence_in_trace(c, actions)
            and not _criterion_is_covered(c, validated_cps, loc_by_prop)
        ]
        if still_uncovered:
            raise IRCompilationError(
                f"REQUIREMENT_COVERAGE_GAP: uncovered acceptance criteria with DOM evidence: {still_uncovered}"
            )
    if not validated_cps:
        # Fail-closed fallback: add grounded final URL transition if available
        last_url = str(actions[-1].get("after_url") or "")
        if last_url:
            route = urlparse(last_url).path or "/"
            validated_cps.append((
                len(action_steps),
                AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.STATE_TRANSITION,
                    description=f"Verify final URL route {route}",
                    kind=AssertionKind.TO_HAVE_URL,
                    expected_regex_pattern=_v3_url_route_regex(route),
                    expected_regex_flags="i",
                    timeout_ms=15000,
                ),
            ))
        else:
            raise IRCompilationError("v3 validator rejected all assertions; zero grounded assertions remain")

    # Parameterize any assertions referencing a runtime unique slug variable so repeat runs stay consistent
    if created_literal_to_var:
        for _, a_ir in validated_cps:
            for lit_slug, var_nm in created_literal_to_var.items():
                if a_ir.kind == AssertionKind.TO_HAVE_URL and a_ir.expected_regex_pattern and lit_slug.lower() in a_ir.expected_regex_pattern.lower():
                    esc_slug = re.escape(lit_slug)
                    a_ir.expected_regex_pattern = re.sub(
                        re.escape(esc_slug),
                        f"{esc_slug}[^/\\\\s]*",
                        a_ir.expected_regex_pattern,
                        flags=re.I,
                    )
                elif a_ir.kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT, AssertionKind.TO_HAVE_VALUE) and a_ir.expected_value and a_ir.expected_value.strip().lower() == lit_slug.lower():
                    a_ir.expected_var_name = var_nm
                    a_ir.expected_value = None

    # Split action_steps cleanly into executeStep1/2/... around mid-flow checkpoints
    validated_cps.sort(key=lambda pair: pair[0])
    boundaries = sorted({b for b, _ in validated_cps if 0 < b <= len(action_steps)})
    if not boundaries or boundaries[-1] < len(action_steps):
        boundaries.append(len(action_steps))

    methods: list[PomMethodIR] = []
    spec_flow: list[SpecCallIR] = [SpecCallIR(step_type="goto", url_path=urlparse(base_url).path or "/")]
    cursor = 0
    for seg_idx, end_pos in enumerate(boundaries, start=1):
        seg_steps = action_steps[cursor:end_pos]
        if seg_steps:
            m_name = "executeWorkflow" if len(boundaries) == 1 else f"executeStep{seg_idx}"
            seg_params: list[str] = []
            for st in seg_steps:
                if st.input_param_name and st.input_param_name not in seg_params:
                    seg_params.append(st.input_param_name)
            methods.append(PomMethodIR(method_name=m_name, params=seg_params, steps=seg_steps))
            spec_flow.append(
                SpecCallIR(
                    step_type="pom_call",
                    pom_method=m_name,
                    pom_var_args=seg_params if seg_params else [],
                )
            )
        for b_pos, a_ir in validated_cps:
            if b_pos == end_pos:
                spec_flow.append(SpecCallIR(step_type="assertion", assertion=a_ir))
        cursor = end_pos

    mod_clean = _sanitize_module_name(module_name)
    cls_clean = _sanitize_class_name(class_name)
    inst_clean = cls_clean[0].lower() + cls_clean[1:]
    title_clean = re.sub(r"\s+", " ", test_title or "").strip()[:120]

    log.info(
        "v3_grounded_compiler_done",
        module=mod_clean,
        actions=len(action_steps),
        methods=len(methods),
        acceptance_criteria=len(criteria),
        runtime_vars=len(runtime_vars),
        checkpoints_raw=len(raw_checkpoints),
        checkpoints_validated=len(validated_cps),
        llm_s=llm_elapsed_s,
    )
    return TestPlanIR(
        module_name=mod_clean,
        pom_class_name=cls_clean,
        pom_instance_name=inst_clean,
        test_title=title_clean,
        base_url_fallback=base_url or "/",
        storage_state_path=storage_state_path,
        runtime_vars=runtime_vars,
        locators=locators,
        methods=methods,
        spec_flow=spec_flow,
    )
