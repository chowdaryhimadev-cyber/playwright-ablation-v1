"""Contract-Locked v4 Compiler & Single-Source Auditor.

Compiles a live-verified `TAOExecutionTrace` directly into `TestPlanIR` (reusing `ts_emitter.js`
and `ast_validator.js`) and audits 100% of required/immutable `Postcondition`s against the
exact `TestContract` without re-parsing raw English prose.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agents.explorer_v2.tao_runner import ExecutedTAOStep, TAOExecutionTrace
from schemas.execution_plan import Postcondition, TestContract
from schemas.test_plan_ir import (
    ActionKind,
    ActionRole,
    ActionStepIR,
    AssertionCheckpoint,
    AssertionIR,
    AssertionKind,
    CheckpointCategory,
    ContainerScopeIR,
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

REPO_ROOT = Path(__file__).resolve().parents[1]

_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[name="(.*)"\]$')
_ROLE_FILTER_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]$')
_BARE_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)$')
_ZONE_ROLE_SPEC_RE = re.compile(r'^zone=([a-z0-9_-]+)>>role=([a-z0-9_-]+)\[name="(.*)"\]$')
_FILTER_ROLE_NAME_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>role=([a-z0-9_-]+)\[name="(.*)"\](?:>>nth=(\d+))?$')
_FILTER_BARE_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>role=([a-z0-9_-]+)(?:>>nth=(\d+))?$')
_FILTER_TEXT_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>text="(.*)"$')
_QUOTED_SPEC_RE = re.compile(r'^(testid|label|placeholder|title|text)="(.*)"$')


def _sanitize_module_name(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (raw or "").strip().lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "mod_" + (s or "workflow")
    return s[:48]


def _sanitize_class_name(raw: str) -> str:
    words = [w for w in re.split(r"[^a-zA-Z0-9]+", (raw or "").strip()) if w]
    cls = "".join(w[0].upper() + w[1:] for w in words) if words else "WorkflowPage"
    if not cls[0].isalpha():
        cls = "Page" + cls
    if not cls.endswith("Page"):
        cls += "Page"
    return cls[:64]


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
    base = _to_camel(preferred)
    if base not in used:
        used.add(base)
        return base
    n = 2
    while f"{base}{n}" in used:
        n += 1
    cand = f"{base}{n}"
    used.add(cand)
    return cand


def _locator_ir_from_spec(
    locator_spec: str,
    *,
    prop_name: str,
    observed_role: str | None = None,
    test_id_attr: str | None = None,
) -> LocatorChainIR:
    spec = (locator_spec or "").strip()

    m_frn = _FILTER_ROLE_NAME_SPEC_RE.match(spec)
    if m_frn:
        c_role, c_text, role, name, nth_s = m_frn.group(1), m_frn.group(2), m_frn.group(3), m_frn.group(4), m_frn.group(5)
        return LocatorChainIR(
            property_name=prop_name,
            container=ContainerScopeIR(role=c_role, match_mode=MatchMode.NONE, has_text=c_text),
            role=role,
            observed_role=observed_role or role,
            match_mode=MatchMode.EXACT,
            value=name,
            exact=True,
            nth_index=int(nth_s) if nth_s is not None else None,
            locator_source="live_captured",
        )

    m_fbr = _FILTER_BARE_ROLE_SPEC_RE.match(spec)
    if m_fbr:
        c_role, c_text, role, nth_s = m_fbr.group(1), m_fbr.group(2), m_fbr.group(3), m_fbr.group(4)
        return LocatorChainIR(
            property_name=prop_name,
            container=ContainerScopeIR(role=c_role, match_mode=MatchMode.NONE, has_text=c_text),
            role=role,
            observed_role=observed_role or role,
            match_mode=MatchMode.NONE,
            nth_index=int(nth_s) if nth_s is not None else None,
            locator_source="live_captured",
        )

    m_ft = _FILTER_TEXT_SPEC_RE.match(spec)
    if m_ft:
        c_role, c_text, txt = m_ft.group(1), m_ft.group(2), m_ft.group(3)
        return LocatorChainIR(
            property_name=prop_name,
            container=ContainerScopeIR(role=c_role, match_mode=MatchMode.NONE, has_text=c_text),
            observed_role=observed_role,
            match_mode=MatchMode.TEXT_EXACT,
            value=txt,
            exact=True,
            locator_source="live_captured",
        )

    m_z = _ZONE_ROLE_SPEC_RE.match(spec)
    if m_z:
        z_role, role, name = m_z.group(1), m_z.group(2), m_z.group(3)
        return LocatorChainIR(
            property_name=prop_name,
            container=ContainerScopeIR(role=z_role, match_mode=MatchMode.NONE),
            role=role,
            observed_role=observed_role or role,
            match_mode=MatchMode.EXACT,
            value=name,
            exact=True,
            locator_source="live_captured",
        )

    m_r = _ROLE_SPEC_RE.match(spec)
    if m_r:
        role, name = m_r.group(1), m_r.group(2)
        return LocatorChainIR(
            property_name=prop_name,
            role=role,
            observed_role=observed_role or role,
            match_mode=MatchMode.EXACT,
            value=name,
            exact=True,
            locator_source="live_captured",
        )

    m_rf = _ROLE_FILTER_SPEC_RE.match(spec)
    if m_rf:
        role, txt = m_rf.group(1), m_rf.group(2)
        return LocatorChainIR(
            property_name=prop_name,
            role=role,
            observed_role=observed_role or role,
            match_mode=MatchMode.NONE,
            has_text=txt,
            locator_source="live_captured",
        )

    m_br = _BARE_ROLE_SPEC_RE.match(spec)
    if m_br:
        role = m_br.group(1)
        return LocatorChainIR(
            property_name=prop_name,
            role=role,
            observed_role=observed_role or role,
            match_mode=MatchMode.NONE,
            locator_source="live_captured",
        )

    m_q = _QUOTED_SPEC_RE.match(spec)
    if m_q:
        kind, val = m_q.group(1), m_q.group(2)
        mode_map = {
            "testid": MatchMode.TEST_ID,
            "label": MatchMode.LABEL_EXACT,
            "placeholder": MatchMode.PLACEHOLDER_EXACT,
            "title": MatchMode.TITLE_EXACT,
            "text": MatchMode.TEXT_EXACT,
        }
        return LocatorChainIR(
            property_name=prop_name,
            observed_role=observed_role,
            match_mode=mode_map[kind],
            value=val,
            exact=True if kind != "testid" else None,
            test_id_attr=(test_id_attr or "data-testid") if kind == "testid" else None,
            locator_source="live_captured",
        )

    if spec.startswith("css="):
        css_sel = spec[4:].strip()
        return LocatorChainIR(
            property_name=prop_name,
            observed_role=observed_role,
            match_mode=MatchMode.FORM_ATTR,
            value=css_sel,
            locator_source="live_captured",
        )

    raise ValueError(f"Unsupported live locator_spec format: {locator_spec!r}")


def _build_anchored_url_regex(url: str, runtime_vars: dict[str, dict[str, Any]]) -> str:
    """Build a safe anchored URL regex pattern (never emitting a vacuous `/\\//i`)."""
    parsed = urlsplit(url)
    path = parsed.path or "/"
    if path == "/":
        return r"^https?:\/\/[^\/]+\/?$"
    obs_slug = str((runtime_vars.get("unique_slug") or {}).get("observed_value") or "")
    prefix = str((runtime_vars.get("unique_slug") or {}).get("prefix") or "")
    escaped_segs: list[str] = []
    for seg in path.strip("/").split("/"):
        if obs_slug and seg.lower() == obs_slug.lower() and prefix:
            escaped_segs.append(re.escape(prefix) + r"[a-z0-9_-]+")
        elif seg.isdigit():
            escaped_segs.append(r"\d+")
        else:
            escaped_segs.append(re.escape(seg))
    joined = r"\/".join(escaped_segs)
    return rf"\/{joined}(?:\/|\?|#|$)"


def _build_assertion_for_postcondition(
    pc: Postcondition,
    *,
    step_id: str,
    runtime_vars: dict[str, dict[str, Any]],
    locator_by_spec: dict[str, str],
    locators: list[LocatorChainIR],
    used_props: set[str],
) -> AssertionIR:
    ev = pc.verified_evidence or {}
    if not ev:
        raise ValueError(f"Required Postcondition '{pc.id}' lacks live verified_evidence.")

    desc = f"[{pc.id}] {pc.description}"
    ckpt_base = dict(
        step_id=step_id,
        requirement_id=pc.id,
        expected_state=pc.description,
        category=CheckpointCategory.WORKFLOW_OUTCOME,
    )

    if pc.kind == "url_matches" and not ev.get("in_page_drawer_fallback"):
        pattern = _build_anchored_url_regex(str(ev.get("url") or "/"), runtime_vars)
        return AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.STATE_TRANSITION,
            description=desc,
            kind=AssertionKind.TO_HAVE_URL,
            expected_regex_pattern=pattern,
            expected_regex_flags="i",
            checkpoint=AssertionCheckpoint(
                target_node_or_container="page.url",
                assertion_type=AssertionKind.TO_HAVE_URL,
                expected_value=pattern,
                evidence=str(ev.get("url") or ""),
                **ckpt_base,
            ),
        )

    # For network_status postconditions, anchor on the observed route URL (idiomatic emitter uses
    # native Promise.all([page.waitForResponse(...), trigger]) + status check). Never duplicate a DOM
    # heading assertion from a sibling text_visible postcondition in the same SubGoal.
    if pc.kind == "network_status":
        pattern = _build_anchored_url_regex(str(ev.get("url") or "/"), runtime_vars)
        return AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.STATE_TRANSITION,
            description=desc,
            kind=AssertionKind.TO_HAVE_URL,
            expected_regex_pattern=pattern,
            expected_regex_flags="i",
            checkpoint=AssertionCheckpoint(
                target_node_or_container="page.url",
                assertion_type=AssertionKind.TO_HAVE_URL,
                expected_value=f"{ev.get('method', 'POST')} {ev.get('path', '')} -> {ev.get('status', 200)}",
                evidence=str(ev.get("status") or ""),
                **ckpt_base,
            ),
        )

    loc_spec = str(ev.get("locator_spec") or "").strip()
    if not loc_spec:
        # Fallback for network_status without an explicit DOM node: anchor on settled URL.
        pattern = _build_anchored_url_regex(str(ev.get("url") or "/"), runtime_vars)
        return AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.STATE_TRANSITION,
            description=desc,
            kind=AssertionKind.TO_HAVE_URL,
            expected_regex_pattern=pattern,
            expected_regex_flags="i",
            checkpoint=AssertionCheckpoint(
                target_node_or_container="page.url",
                assertion_type=AssertionKind.TO_HAVE_URL,
                expected_value=pattern,
                evidence=str(ev.get("status") or ""),
                **ckpt_base,
            ),
        )

    # Detect runtime slug in ANY bound DOM locator/text so exploration-time slugs are never hardcoded.
    matched_rv_info = next(
        (
            rv
            for rv in runtime_vars.values()
            if str(rv.get("observed_value") or "").strip()
            and (
                str(rv.get("observed_value")).lower() in loc_spec.lower()
                or str(rv.get("observed_value")).lower() in str(ev.get("observed_text") or "").lower()
            )
        ),
        None,
    )
    if matched_rv_info is not None:
        ev = dict(ev)
        ev["uses_runtime_var"] = True
        ev["runtime_var_name"] = str(matched_rv_info.get("var_name") or "uniqueSlugVal")

    if ev.get("uses_runtime_var") and ev.get("runtime_var_name"):
        rv_info = matched_rv_info or next(
            (rv for rv in runtime_vars.values() if rv.get("var_name") == ev.get("runtime_var_name")),
            {},
        )
        slug_prefix = str(rv_info.get("prefix") or "").strip()
        obs_slug = str(rv_info.get("observed_value") or "").strip()
        if obs_slug and obs_slug.lower() in loc_spec.lower() and slug_prefix:
            role_for_dyn = str(ev.get("role") or "heading")
            dyn_key = f"dyn_regex:{role_for_dyn}:^{re.escape(slug_prefix)}"
            if dyn_key in locator_by_spec:
                prop = locator_by_spec[dyn_key]
            else:
                prop = _alloc_unique_prop(f"{slug_prefix}_{role_for_dyn}", used_props)
                locators.append(
                    LocatorChainIR(
                        property_name=prop,
                        role=role_for_dyn,
                        observed_role=role_for_dyn,
                        match_mode=MatchMode.REGEX,
                        value=rf"^{re.escape(slug_prefix)}",
                        regex_flags="i",
                        locator_source="live_captured",
                    )
                )
                locator_by_spec[dyn_key] = prop
            loc_spec = dyn_key

    if loc_spec in locator_by_spec:
        prop = locator_by_spec[loc_spec]
    else:
        seed = str(ev.get("observed_text") or ev.get("name") or pc.id)[:36]
        suffix = str(ev.get("role") or "el")
        prop = _alloc_unique_prop(f"{seed}_{suffix}", used_props)
        loc_ir = _locator_ir_from_spec(
            loc_spec,
            prop_name=prop,
            observed_role=ev.get("role"),
            test_id_attr=ev.get("test_id_attr"),
        )
        locators.append(loc_ir)
        locator_by_spec[loc_spec] = prop

    if ev.get("assertion_kind") == "value":
        obs_val = str(ev.get("observed_value") or ev.get("observed_text") or "").strip()
        return AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.EXPLICIT_INTENT,
            description=desc,
            kind=AssertionKind.TO_HAVE_VALUE,
            target_property=prop,
            expected_value=obs_val,
            checkpoint=AssertionCheckpoint(
                target_node_or_container=prop,
                assertion_type=AssertionKind.TO_HAVE_VALUE,
                expected_value=obs_val,
                evidence=loc_spec,
                **ckpt_base,
            ),
        )

    states = ev.get("states") or {}
    if pc.kind == "element_state" and isinstance(states.get("checked"), bool):
        is_checked = bool(states["checked"])
        return AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.EXPLICIT_INTENT,
            description=desc,
            kind=AssertionKind.TO_BE_CHECKED,
            negated=not is_checked,
            target_property=prop,
            checkpoint=AssertionCheckpoint(
                target_node_or_container=prop,
                assertion_type=AssertionKind.TO_BE_CHECKED,
                expected_value=str(is_checked).lower(),
                evidence=loc_spec,
                **ckpt_base,
            ),
        )

    if ev.get("uses_runtime_var") and ev.get("runtime_var_name"):
        var_nm = str(ev["runtime_var_name"])
        return AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.EXPLICIT_INTENT,
            description=desc,
            kind=AssertionKind.TO_CONTAIN_TEXT,
            target_property=prop,
            expected_var_name=var_nm,
            checkpoint=AssertionCheckpoint(
                target_node_or_container=prop,
                assertion_type=AssertionKind.TO_CONTAIN_TEXT,
                expected_value=f"${{{var_nm}}}",
                evidence=loc_spec,
                **ckpt_base,
            ),
        )

    obs_text = str(ev.get("observed_text") or "").strip()
    ev_role = str(ev.get("role") or "").lower()
    ev_src = str(ev.get("name_source") or "").lower()
    is_form_or_synthetic_name = (
        ev_role in ("combobox", "listbox", "textbox", "searchbox", "spinbutton", "checkbox", "radio", "switch")
        or ev_src in ("attr", "icon_class", "tooltip", "placeholder", "none")
    )
    if obs_text and not is_form_or_synthetic_name:
        return AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.EXPLICIT_INTENT,
            description=desc,
            kind=AssertionKind.TO_CONTAIN_TEXT,
            target_property=prop,
            expected_value=obs_text,
            checkpoint=AssertionCheckpoint(
                target_node_or_container=prop,
                assertion_type=AssertionKind.TO_CONTAIN_TEXT,
                expected_value=obs_text,
                evidence=loc_spec,
                **ckpt_base,
            ),
        )

    return AssertionIR(
        obligation_id="O1",
        provenance=ProvenanceTag.EXPLICIT_INTENT,
        description=desc,
        kind=AssertionKind.TO_BE_VISIBLE,
        target_property=prop,
        checkpoint=AssertionCheckpoint(
            target_node_or_container=prop,
            assertion_type=AssertionKind.TO_BE_VISIBLE,
            expected_value="visible",
            evidence=loc_spec,
            **ckpt_base,
        ),
    )


def compile_tao_trace_to_ir(trace: TAOExecutionTrace) -> TestPlanIR:
    """Deterministically compile a passing `TAOExecutionTrace` into a strict `TestPlanIR`."""
    if not trace.all_passed:
        raise ValueError(f"Cannot compile failed TAOExecutionTrace: {trace.failure_reason}")
    contract = trace.contract.validate_contract()

    parsed_start = urlsplit(contract.start_url)
    route_path = parsed_start.path or "/"
    if parsed_start.query:
        route_path = f"{route_path}?{parsed_start.query}"
    module_name = _sanitize_module_name(contract.contract_id or route_path)
    pom_class = _sanitize_class_name(module_name)
    pom_instance = pom_class[0].lower() + pom_class[1:]

    runtime_var_irs: list[RuntimeVarIR] = []
    for rv in trace.runtime_vars.values():
        runtime_var_irs.append(
            RuntimeVarIR(
                var_name=str(rv["var_name"]),
                source="unique_value",
                unique_shape=UniqueValueShape.SLUG,
                prefix=str(rv.get("prefix") or "qa"),
            )
        )

    locators: list[LocatorChainIR] = []
    locator_by_spec: dict[str, str] = {}
    used_props: set[str] = set()
    methods: list[PomMethodIR] = []
    spec_flow: list[SpecCallIR] = [SpecCallIR(step_type="goto", url_path=route_path)]
    checkpoints: list[AssertionCheckpoint] = []

    steps_by_sg: dict[str, list[ExecutedTAOStep]] = {}
    for st in trace.steps:
        steps_by_sg.setdefault(st.subgoal_id, []).append(st)

    for sg in contract.subgoals:
        sg_steps = steps_by_sg.get(sg.id) or []
        method_steps: list[ActionStepIR] = []
        method_params: list[str] = []
        call_var_args: list[str | None] = []

        for st in sg_steps:
            if st.action == "scroll":
                continue
            if st.action == "reload":
                method_steps.append(
                    ActionStepIR(
                        kind=ActionKind.RELOAD,
                        target_property="root",
                        step_index=st.step_index,
                        action_role=ActionRole.NAVIGATION,
                    )
                )
                continue
            if st.action == "go_back":
                method_steps.append(
                    ActionStepIR(
                        kind=ActionKind.GO_BACK,
                        target_property="root",
                        step_index=st.step_index,
                        action_role=ActionRole.NAVIGATION,
                    )
                )
                continue
            if st.action == "press":
                method_steps.append(
                    ActionStepIR(
                        kind=ActionKind.KEYBOARD_PRESS,
                        target_property="root",
                        step_index=st.step_index,
                        key_name=st.key or "Enter",
                        action_role=ActionRole.BUSINESS_MUTATION,
                    )
                )
                continue
            if st.action == "navigate":
                method_steps.append(
                    ActionStepIR(
                        kind=ActionKind.NAVIGATE_TO_DEST,
                        target_property="root",
                        step_index=st.step_index,
                        route_url=st.url or "/",
                        action_role=ActionRole.NAVIGATION,
                    )
                )
                continue

            if not st.locator_spec:
                raise ValueError(f"Step #{st.step_index} ({st.action}) missing live-verified locator_spec.")
            if st.locator_spec in locator_by_spec:
                prop = locator_by_spec[st.locator_spec]
            else:
                seed = str(st.element_name or st.element_test_id or st.action)[:36]
                suffix = str(st.element_role or "el")
                prop = _alloc_unique_prop(f"{seed}_{suffix}", used_props)
                loc_ir = _locator_ir_from_spec(
                    st.locator_spec,
                    prop_name=prop,
                    observed_role=st.element_role,
                    test_id_attr=st.element_test_id_attr,
                )
                locators.append(loc_ir)
                locator_by_spec[st.locator_spec] = prop

            if st.action == "click":
                method_steps.append(
                    ActionStepIR(
                        kind=ActionKind.CLICK,
                        target_property=prop,
                        step_index=st.step_index,
                        action_role=ActionRole.LOGIN_SETUP if sg.kind == "auth" else ActionRole.BUSINESS_MUTATION,
                    )
                )
            elif st.action == "fill":
                if st.secret_env_var:
                    method_steps.append(
                        ActionStepIR(
                            kind=ActionKind.FILL,
                            target_property=prop,
                            step_index=st.step_index,
                            default_test_value=f"${{ENV:{st.secret_env_var}}}",
                            value_source=ValueSourceKind.SECRET_ENV,
                            secret_env_var=st.secret_env_var,
                            action_role=(
                                ActionRole.LOGIN_SETUP
                                if st.secret_env_var == "TEST_PASSWORD"
                                else ActionRole.BUSINESS_MUTATION
                            ),
                        )
                    )
                elif st.runtime_var_name:
                    if st.runtime_var_name not in method_params:
                        method_params.append(st.runtime_var_name)
                        call_var_args.append(st.runtime_var_name)
                    method_steps.append(
                        ActionStepIR(
                            kind=ActionKind.FILL,
                            target_property=prop,
                            step_index=st.step_index,
                            input_param_name=st.runtime_var_name,
                            value_source=ValueSourceKind.UNIQUE_VALUE,
                            action_role=ActionRole.BUSINESS_MUTATION,
                        )
                    )
                else:
                    method_steps.append(
                        ActionStepIR(
                            kind=ActionKind.FILL,
                            target_property=prop,
                            step_index=st.step_index,
                            default_test_value=st.input_template or "",
                            value_source=ValueSourceKind.LITERAL,
                            action_role=ActionRole.LOGIN_SETUP if sg.kind == "auth" else ActionRole.BUSINESS_MUTATION,
                        )
                    )
            elif st.action == "select":
                method_steps.append(
                    ActionStepIR(
                        kind=ActionKind.SELECT_OPTION,
                        target_property=prop,
                        step_index=st.step_index,
                        default_test_value=st.input_template or "",
                        action_role=ActionRole.BUSINESS_MUTATION,
                    )
                )

        if method_steps:
            m_name = f"executeSubGoal{sg.order}"
            methods.append(PomMethodIR(method_name=m_name, params=method_params, steps=method_steps))
            spec_flow.append(
                SpecCallIR(
                    step_type="pom_call",
                    pom_method=m_name,
                    pom_var_args=call_var_args,
                )
            )

        seen_sg_assertions: dict[tuple[str, str, str], AssertionIR] = {}
        for pc in sg.postconditions:
            if not pc.verified_evidence and not pc.required:
                continue
            assertion_ir = _build_assertion_for_postcondition(
                pc,
                step_id=f"subgoal_{sg.order}",
                runtime_vars=trace.runtime_vars,
                locator_by_spec=locator_by_spec,
                locators=locators,
                used_props=used_props,
            )
            dedup_key = (
                assertion_ir.kind.value,
                str(assertion_ir.target_property or ""),
                str(
                    assertion_ir.expected_var_name
                    or assertion_ir.expected_value
                    or assertion_ir.expected_regex_pattern
                    or ""
                ),
            )
            if dedup_key in seen_sg_assertions:
                existing = seen_sg_assertions[dedup_key]
                if f"[{pc.id}]" not in existing.description:
                    existing.description = f"[{pc.id}] {existing.description}"
                continue
            seen_sg_assertions[dedup_key] = assertion_ir
            if assertion_ir.checkpoint is not None:
                checkpoints.append(assertion_ir.checkpoint)
            spec_flow.append(SpecCallIR(step_type="assertion", assertion=assertion_ir))

    return TestPlanIR(
        module_name=module_name,
        pom_class_name=pom_class,
        pom_instance_name=pom_instance,
        test_title=f"{contract.contract_id}: {contract.title}",
        base_url_fallback=route_path,
        runtime_vars=runtime_var_irs,
        locators=locators,
        methods=methods,
        spec_flow=spec_flow,
        checkpoints=checkpoints,
    )


def audit_v4_contract_coverage(
    contract: TestContract,
    test_plan_ir: TestPlanIR | None,
    spec_code: str,
    *,
    baseline_contract: TestContract | None = None,
) -> dict[str, Any]:
    """Single-source contract audit: verifies 100% of required Postconditions are emitted and intact."""
    errors: list[str] = []
    if baseline_contract is not None:
        try:
            baseline_contract.enforce_immutable_postconditions(contract)
        except ValueError as imm_err:
            errors.append(str(imm_err))

    required_pcs = [pc for sg in contract.subgoals for pc in sg.postconditions if pc.required]
    ir_covered_ids: set[str] = set()
    if test_plan_ir is not None:
        ir_assertions = [
            c.assertion for c in test_plan_ir.spec_flow if c.step_type == "assertion" and c.assertion is not None
        ]
        for a in ir_assertions:
            if a.checkpoint and a.checkpoint.requirement_id:
                ir_covered_ids.add(a.checkpoint.requirement_id)
            for tag_id in re.findall(r"\[([A-Za-z]+-\d+)\]", a.description or ""):
                ir_covered_ids.add(tag_id)

    expect_count = len(re.findall(r"\bexpect\s*\(", spec_code or ""))
    covered_ids: list[str] = []
    missing_ids: list[str] = []

    for pc in required_pcs:
        in_ir = True if test_plan_ir is None else (pc.id in ir_covered_ids)
        in_spec = f"[{pc.id}]" in (spec_code or "")
        has_evidence = bool(pc.verified_evidence)
        if in_ir and in_spec and has_evidence and expect_count >= 1:
            covered_ids.append(pc.id)
        else:
            missing_ids.append(pc.id)
            reasons = []
            if not has_evidence:
                reasons.append("missing live verified_evidence")
            if not in_ir:
                reasons.append("missing from TestPlanIR assertions")
            if not in_spec:
                reasons.append("missing from emitted .spec.ts")
            errors.append(f"Postcondition '{pc.id}' uncovered ({', '.join(reasons)}).")

    return {
        "passed": len(errors) == 0 and len(missing_ids) == 0 and len(required_pcs) >= 1,
        "required_total": len(required_pcs),
        "covered_ids": covered_ids,
        "missing_ids": missing_ids,
        "expect_count": expect_count,
        "errors": errors,
    }


def emit_and_validate_v4_ir(
    ir: TestPlanIR,
    output_dir: Path,
) -> tuple[Path, Path, dict[str, Any]]:
    """Emit TypeScript POM + spec via `validators/ts_emitter.js` and validate via `validators/ast_validator.js`."""
    output_dir = Path(output_dir).resolve()
    pages_dir = output_dir / "pages"
    tests_dir = output_dir / "tests"
    qa_helper_dir = tests_dir / "_qa"
    pages_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    qa_helper_dir.mkdir(parents=True, exist_ok=True)

    base_page = pages_dir / "BasePage.ts"
    if not base_page.exists():
        base_page.write_text(
            "import { Locator, Page } from '@playwright/test';\n"
            "export class BasePage {\n"
            "  public readonly root: Locator;\n"
            "  public readonly dialogMessages: string[] = [];\n"
            "  constructor(protected page: Page) { this.root = page.locator(':root'); }\n"
            "  public async waitForAppHydration(): Promise<void> {\n"
            "    await this.page.waitForLoadState('domcontentloaded');\n"
            "  }\n"
            "}\n",
            encoding="utf-8",
        )

    failure_obs = qa_helper_dir / "failure_observation.ts"
    if not failure_obs.exists():
        failure_obs.write_text(
            "export { test } from '@playwright/test';\n",
            encoding="utf-8",
        )

    ir_path = output_dir / f"{ir.module_name}.test_plan_ir.json"
    ir_path.write_text(ir.model_dump_json(indent=2), encoding="utf-8")

    pom_path = pages_dir / f"{ir.module_name}Page.ts"
    spec_path = tests_dir / f"{ir.module_name}.spec.ts"

    emit_proc = subprocess.run(
        ["node", str(REPO_ROOT / "validators" / "ts_emitter.js"), str(ir_path), str(pom_path), str(spec_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if emit_proc.returncode != 0:
        raise RuntimeError(f"ts_emitter.js failed ({emit_proc.returncode}): {emit_proc.stdout}\n{emit_proc.stderr}")

    ast_env = os.environ.copy()
    ast_env["QA_WORKSPACE_OUTPUT"] = str(output_dir)
    ast_proc = subprocess.run(
        ["node", str(REPO_ROOT / "validators" / "ast_validator.js"), str(pom_path), str(spec_path)],
        cwd=str(REPO_ROOT),
        env=ast_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    ast_report: dict[str, Any] = {
        "passed": ast_proc.returncode == 0,
        "returncode": ast_proc.returncode,
        "stdout": ast_proc.stdout.strip(),
        "stderr": ast_proc.stderr.strip(),
    }
    return pom_path, spec_path, ast_report


def resolve_auth_profile_path(profile_name: str, base_dir: Path | None = None) -> Path:
    """Resolve a safe named auth profile `<name>` to `.auth/<name>.json` with path-traversal protection."""
    cleaned = (profile_name or "").strip()
    if not cleaned or not re.match(r"^[a-zA-Z0-9._-]+$", cleaned):
        raise ValueError(f"Invalid auth profile name {profile_name!r}; use only alphanumeric, '.', '_', or '-'.")
    root = Path(base_dir).resolve() if base_dir is not None else REPO_ROOT.resolve()
    return (root / ".auth" / f"{cleaned}.json").resolve()


async def run_v4_pipeline(
    *,
    base_url: str | None = None,
    workflow: str | None = None,
    contract_path: str | Path | None = None,
    reset_state_cmd: str | None = None,
    headless: bool = True,
    verify_ablation: bool = False,
    max_mutations: int | None = None,
    use_auth: bool = False,
    run_id: str | None = None,
    output_root: Path | None = None,
    decider: Any | None = None,
    env_values: dict[str, str] | None = None,
    emit_style: str = "idiomatic",
    use_cache: bool = False,
    cache_dir: Path | str = Path(".qa-cache"),
    max_repair_rounds: int = 2,
    auth_profile: str | None = None,
    save_auth_profile: str | None = None,
    storage_state_path: str | Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """End-to-end `--engine v4` pipeline: Contract -> TAO/Cache -> Reset -> Emit -> AST -> Replay -> Ablation -> Audit."""
    import uuid
    from playwright.async_api import async_playwright
    from agents.explorer_v2.tao_runner import LLMTAODecider, TAORunner
    from agents.planner_v4 import load_contract, plan_contract_from_goal
    from utils.v4_agent_audit import AgentAuditRecorder, build_and_write_failure_autopsy
    from utils.v4_idiomatic_emitter import emit_and_validate_v4_idiomatic
    from utils.v4_step_cache import default_cache_path, replay_cached_contract
    from validators.standalone_ablation_gate import run_standalone_ablation_gate

    eff_run_id = run_id or uuid.uuid4().hex
    run_dir = Path(output_root) if output_root is not None else (REPO_ROOT / "qa-artifacts" / eff_run_id)
    out_dir = run_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    audit_rec = AgentAuditRecorder(run_dir)

    load_storage_path: Path | None = None
    save_storage_path: Path | None = None
    if save_auth_profile:
        save_storage_path = (
            Path(storage_state_path).resolve()
            if storage_state_path
            else resolve_auth_profile_path(save_auth_profile)
        )
    if auth_profile:
        load_storage_path = resolve_auth_profile_path(auth_profile)
        if not load_storage_path.is_file():
            raise FileNotFoundError(f"Saved auth profile {auth_profile!r} not found at {load_storage_path}")
    elif storage_state_path and not save_auth_profile:
        load_storage_path = Path(storage_state_path).resolve()
        if not load_storage_path.is_file():
            raise FileNotFoundError(f"storageState file not found at {load_storage_path}")
    if load_storage_path is not None:
        use_auth = True

    audit_rec.emit("CONTRACT_PLANNER", "planner_v4.py::plan_contract_from_goal", "start", detail=f"url={base_url or contract_path}")
    if contract_path:
        baseline_contract = load_contract(contract_path)
        if base_url:
            baseline_contract = baseline_contract.model_copy(update={"start_url": base_url})
    elif workflow and base_url:
        baseline_contract = plan_contract_from_goal(
            workflow,
            base_url,
            auth_profile=auth_profile or (load_storage_path.stem if load_storage_path else None),
            reset_state_cmd=reset_state_cmd,
        )
    else:
        audit_rec.emit("CONTRACT_PLANNER", "v4_contract_compiler.py::run_v4_pipeline", "fail", detail="Missing contract or workflow+url")
        raise ValueError("--engine v4 requires either --contract <path> or both --workflow and --url.")
    audit_rec.emit(
        "CONTRACT_PLANNER",
        "planner_v4.py::plan_contract_from_goal",
        "pass",
        detail=f"contract={baseline_contract.contract_id} subgoals={len(baseline_contract.subgoals)}",
    )

    eff_reset = reset_state_cmd or baseline_contract.reset_state_cmd
    parsed = urlsplit(baseline_contract.start_url)
    origin_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else baseline_contract.start_url

    cache_metrics: dict[str, Any] | None = None
    trace: TAOExecutionTrace | None = None
    active_runner: TAORunner | None = None
    trace_path = run_dir / "v4_trace.json"
    unexpected_exc: str | None = None

    def _write_flight_recorder() -> None:
        from agents.explorer_v2.tao_runner import _collect_secret_literals, _redact_text

        secret_lits = _collect_secret_literals(env_values or {})
        fallback_outcomes = active_runner.last_subgoal_outcomes if active_runner is not None else []
        fallback_turns = active_runner.last_turn_records if active_runner is not None else []
        payload = {
            "run_id": eff_run_id,
            "contract_id": baseline_contract.contract_id,
            "start_url": baseline_contract.start_url,
            "tao_all_passed": trace.all_passed if trace is not None else False,
            "tao_failure_reason": (
                trace.failure_reason
                if trace is not None
                else (unexpected_exc or "TAO did not produce a trace")
            ),
            "steps_executed": len(trace.steps) if trace is not None else 0,
            "planned_contract": baseline_contract.to_yaml_dict(),
            "subgoal_outcomes": trace.subgoal_outcomes if trace is not None else fallback_outcomes,
            "turn_records": [
                r.model_dump(mode="json")
                for r in (trace.turn_records if trace is not None else fallback_turns)
            ],
            "subgoal_aria_snapshots": (
                dict(trace.subgoal_aria_snapshots)
                if trace is not None
                else dict(active_runner.last_subgoal_aria_snapshots if active_runner is not None else {})
            ),
            "vision_fallbacks_used": (
                trace.vision_fallbacks_used
                if trace is not None
                else (active_runner.last_vision_fallbacks_used if active_runner is not None else 0)
            ),
            "app_bug_detected": bool(trace.app_bug_detected) if trace is not None else False,
            "app_bug_reason": trace.app_bug_reason if trace is not None else None,
            "app_bug_signals": (
                list(trace.app_bug_signals)
                if trace is not None
                else list(active_runner.last_app_bug_signals if active_runner is not None else [])
            ),
            "ignored_third_party_pageerrors": (
                list(trace.ignored_third_party_pageerrors)
                if trace is not None
                else list(active_runner.last_ignored_third_party_pageerrors if active_runner is not None else [])
            ),
        }
        raw_json = json.dumps(payload, indent=2, ensure_ascii=False)
        redacted_json = _redact_text(raw_json, secret_lits) or raw_json
        trace_path.write_text(redacted_json, encoding="utf-8")

    saved_cookies_count: int | None = None
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=headless)
            ctx_kwargs: dict[str, Any] = {"viewport": {"width": 1280, "height": 720}}
            if load_storage_path is not None:
                ctx_kwargs["storage_state"] = str(load_storage_path)
            context = await browser.new_context(**ctx_kwargs)
            page = await context.new_page()
            try:
                if use_cache:
                    cpath = default_cache_path(baseline_contract.contract_id, cache_dir=cache_dir)
                    cache_res = await replay_cached_contract(
                        page,
                        baseline_contract,
                        cpath,
                        decider or LLMTAODecider(),
                        env_values=env_values,
                    )
                    trace = cache_res.trace
                    cache_metrics = {
                        "cache_hits": cache_res.cache_hits,
                        "cache_misses": cache_res.cache_misses,
                        "llm_calls": cache_res.llm_calls,
                        "healed_steps": cache_res.healed_steps,
                        "cache_path": cache_res.cache_path,
                    }
                else:
                    active_runner = TAORunner(decider=decider, env_values=env_values, audit_recorder=audit_rec)
                    trace = await active_runner.run(page, baseline_contract)
                if trace is not None and trace.all_passed and save_storage_path is not None:
                    save_storage_path.parent.mkdir(parents=True, exist_ok=True)
                    state_dict = await context.storage_state(path=str(save_storage_path))
                    saved_cookies_count = len((state_dict or {}).get("cookies") or [])
            finally:
                await context.close()
                await browser.close()
    except Exception as exc:
        unexpected_exc = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _write_flight_recorder()

    assert trace is not None
    summary: dict[str, Any] = {
        "engine": "v4",
        "emit_style": emit_style,
        "run_id": eff_run_id,
        "contract_id": baseline_contract.contract_id,
        "contract_title": baseline_contract.title,
        "trace_path": str(trace_path),
        "planned_subgoals_count": len(baseline_contract.subgoals),
        "subgoal_statuses": dict(trace.subgoal_statuses),
        "recoverable_errors_count": len(trace.recoverable_errors),
        "tao_all_passed": trace.all_passed,
        "tao_failure_reason": trace.failure_reason,
        "steps_executed": len(trace.steps),
        "vision_calls_used": trace.vision_fallbacks_used,
    }
    if cache_metrics is not None:
        summary["cache_metrics"] = cache_metrics
    if load_storage_path is not None:
        summary["auth_profile"] = auth_profile or load_storage_path.stem
        summary["loaded_storage_state_path"] = str(load_storage_path)
    if save_storage_path is not None and trace.all_passed:
        summary["saved_auth_profile"] = save_auth_profile
        summary["saved_storage_state_path"] = str(save_storage_path)
        summary["saved_cookies_count"] = saved_cookies_count or 0

    if getattr(trace, "ignored_third_party_pageerrors", None):
        summary["ignored_third_party_pageerrors"] = list(trace.ignored_third_party_pageerrors)

    def _finalize_autopsy(
        *,
        passed: bool,
        first_failed_agent: Any = None,
        owner_code: str | None = None,
        failure_code: str | None = None,
        subgoal_id: str | None = None,
        turn_range: str | None = None,
        expected_pc: dict[str, Any] | None = None,
        observed_aria_excerpt: str | None = None,
        pageerror_details: dict[str, Any] | None = None,
        repair_rounds_used: int = 0,
    ) -> None:
        summary["failure_autopsy"] = {
            "status": "PASSED" if passed else "FAILED",
            "first_failed_agent": first_failed_agent,
            "owner_code": owner_code,
            "failure_code": failure_code,
        }
        build_and_write_failure_autopsy(
            run_dir,
            passed=passed,
            first_failed_agent=first_failed_agent,
            owner_code=owner_code,
            failure_code=failure_code,
            subgoal_id=subgoal_id,
            turn_range=turn_range,
            expected_pc=expected_pc,
            observed_aria_excerpt=observed_aria_excerpt,
            pageerror_details=pageerror_details,
            explorer_actions_completed=len(trace.steps),
            vision_calls=trace.vision_fallbacks_used,
            repair_rounds_used=repair_rounds_used,
            out_dir=out_dir,
        )

    if not trace.all_passed:
        if getattr(trace, "bot_wall_detected", False):
            bot_reason = trace.bot_wall_reason or trace.failure_reason or "Bot-wall / CAPTCHA challenge detected."
            bot_phase = str(getattr(trace, "bot_wall_phase", None) or "INIT")
            summary["verdict"] = "BOT_WALL_BLOCKED"
            summary["bot_wall_reason"] = bot_reason
            summary["classification_reason"] = bot_reason
            summary["repair_rounds_used"] = 0
            summary["repair_history"] = []
            _finalize_autopsy(
                passed=False,
                first_failed_agent="INIT_LISTENER" if bot_phase == "INIT" else "BROWSER_EXPLORER",
                owner_code="tao_runner.py::_detect_bot_wall_challenge",
                failure_code="BOT_WALL_BLOCKED",
                subgoal_id=bot_phase,
                observed_aria_excerpt=getattr(trace, "bot_wall_aria_excerpt", None),
                repair_rounds_used=0,
            )
            (run_dir / "v4_verdict.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
            return 2, summary
        if getattr(trace, "app_bug_detected", False):
            bug_reason = trace.app_bug_reason or trace.failure_reason or "Server returned HTTP 5xx or uncaught pageerror."
            sigs = list(trace.app_bug_signals or [])
            first_sig = sigs[0] if sigs else {}
            is_pe = first_sig.get("kind") == "pageerror"
            is_init = str(first_sig.get("phase") or first_sig.get("subgoal_id") or "") == "INIT"
            summary["verdict"] = "APP_BUG"
            summary["app_bug_reason"] = bug_reason
            summary["classification_reason"] = bug_reason
            summary["app_bug_signals"] = sigs
            summary["repair_rounds_used"] = 0
            summary["repair_history"] = []
            _finalize_autopsy(
                passed=False,
                first_failed_agent="INIT_LISTENER" if is_init else "BROWSER_EXPLORER",
                owner_code="tao_runner.py::_extract_step_app_bug_signals",
                failure_code=("INIT_PAGEERROR_APP_BUG" if (is_pe and is_init) else ("LIVE_PAGEERROR_APP_BUG" if is_pe else "LIVE_HTTP_5XX_APP_BUG")),
                subgoal_id=str(first_sig.get("subgoal_id") or "INIT"),
                pageerror_details=first_sig if is_pe else None,
                repair_rounds_used=0,
            )
            (run_dir / "v4_verdict.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
            return 1, summary
        failed_pc = getattr(trace, "last_failed_pc", None)
        failed_sg = (failed_pc or {}).get("subgoal_id") or next(
            (k for k, v in trace.subgoal_statuses.items() if v != "passed"), None
        )
        sg_turns = [r.turn_index for r in trace.turn_records if r.subgoal_id == failed_sg] if failed_sg else []
        t_range = f"T{min(sg_turns)}-T{max(sg_turns)}" if sg_turns else None
        aria_exc = (trace.subgoal_aria_snapshots or {}).get(failed_sg or "") if failed_sg else None
        if failed_pc:
            pc_kind = str(failed_pc.get("kind") or "")
            f_code = "PC_TEXT_BIND_MISMATCH" if pc_kind in ("text_visible", "entity_persisted") else "PC_ABSTRACT_SIGNAL_UNBINDABLE"
            _finalize_autopsy(
                passed=False,
                first_failed_agent="POSTCONDITION_BINDER",
                owner_code="tao_runner.py::_bind_postcondition_evidence",
                failure_code=f_code,
                subgoal_id=failed_sg,
                turn_range=t_range,
                expected_pc=failed_pc,
                observed_aria_excerpt=aria_exc,
                repair_rounds_used=0,
            )
        else:
            _finalize_autopsy(
                passed=False,
                first_failed_agent="BROWSER_EXPLORER",
                owner_code="tao_runner.py::TAORunner.run",
                failure_code="EXPLORER_ACTION_ERROR",
                subgoal_id=failed_sg,
                turn_range=t_range,
                observed_aria_excerpt=aria_exc,
                repair_rounds_used=0,
            )
        (run_dir / "v4_verdict.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        return 2, summary

    if eff_reset:
        reset_proc = subprocess.run(eff_reset, shell=True, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60)
        summary["post_tao_reset_rc"] = reset_proc.returncode
        if reset_proc.returncode != 0:
            summary["error"] = f"reset_state_cmd failed ({reset_proc.returncode}): {reset_proc.stderr.strip()}"
            (run_dir / "v4_verdict.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
            return 2, summary

    if emit_style == "pom":
        ir = compile_tao_trace_to_ir(trace)
        pom_path, spec_path, ast_report = emit_and_validate_v4_ir(ir, out_dir)
        spec_code = spec_path.read_text(encoding="utf-8")
        audit = audit_v4_contract_coverage(trace.contract, ir, spec_code, baseline_contract=baseline_contract)
        summary["pom_path"] = str(pom_path)
    else:
        spec_path, ast_report = emit_and_validate_v4_idiomatic(
            trace, out_dir, storage_state_path=load_storage_path
        )
        spec_code = spec_path.read_text(encoding="utf-8")
        audit = audit_v4_contract_coverage(trace.contract, None, spec_code, baseline_contract=baseline_contract)

    summary["spec_path"] = str(spec_path)
    summary["ast"] = ast_report
    summary["contract_audit"] = audit

    if not audit["passed"] or (not ast_report["passed"] and (max_repair_rounds <= 0 or emit_style == "pom")):
        audit_rec.emit("EMITTER_AND_REPAIR", "v4_idiomatic_emitter.py::emit_and_validate_v4_idiomatic", "fail", detail="AST or contract audit failed")
        _finalize_autopsy(
            passed=False,
            first_failed_agent="EMITTER_AND_REPAIR",
            owner_code="v4_idiomatic_emitter.py::emit_and_validate_v4_idiomatic",
            failure_code="AST_VIOLATION" if not ast_report["passed"] else "CONTRACT_AUDIT_FAILED",
            repair_rounds_used=0,
        )
        (run_dir / "v4_verdict.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        return 2, summary

    from utils.v4_repair_loop import run_v4_verify_and_repair_loop

    trace_payload: dict[str, Any] | None = None
    try:
        trace_payload = json.loads(trace_path.read_text(encoding="utf-8"))
    except Exception:
        trace_payload = None

    loop_res = run_v4_verify_and_repair_loop(
        spec_path,
        out_dir=out_dir,
        origin_url=origin_url,
        use_auth=use_auth,
        verify_ablation=verify_ablation,
        max_mutations=max_mutations if max_mutations is not None else 8,
        reset_state_cmd=eff_reset,
        env_values=env_values,
        trace_payload=trace_payload,
        initial_ast_report=ast_report,
        max_repair_rounds=max(0, int(max_repair_rounds)),
        storage_state_path=load_storage_path,
        audit_recorder=audit_rec,
    )
    if loop_res.get("final_ast") is not None:
        summary["ast"] = loop_res["final_ast"]
    summary["initial_playwright"] = loop_res["initial_playwright"]
    summary["baseline_replay"] = loop_res["final_playwright"]
    summary["initial_ablation"] = loop_res["initial_ablation"]
    if loop_res["final_ablation"] is not None:
        summary["ablation"] = loop_res["final_ablation"]
    summary["repair_rounds_used"] = loop_res["repair_rounds_used"]
    summary["repair_history"] = loop_res["repair_history"]
    summary["verdict"] = loop_res["verdict"]
    if loop_res.get("classification_reason"):
        summary["classification_reason"] = loop_res["classification_reason"]
    if loop_res.get("app_bug_reason"):
        summary["app_bug_reason"] = loop_res["app_bug_reason"]
    if loop_res.get("app_bug_signals"):
        summary["app_bug_signals"] = loop_res["app_bug_signals"]

    if trace_payload is not None and loop_res["repair_history"]:
        trace_payload["repair_history"] = loop_res["repair_history"]
        trace_payload["final_verdict"] = loop_res["verdict"]
        trace_path.write_text(json.dumps(trace_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    final_rc = int(loop_res["exit_code"])
    final_verdict = str(loop_res.get("verdict") or "").upper()
    if final_rc == 0:
        _finalize_autopsy(passed=True, repair_rounds_used=int(loop_res.get("repair_rounds_used") or 0))
    elif final_verdict == "APP_BUG":
        sigs = list(loop_res.get("app_bug_signals") or [])
        first_sig = sigs[0] if sigs else {}
        is_pe = first_sig.get("kind") == "pageerror"
        _finalize_autopsy(
            passed=False,
            first_failed_agent="EMITTER_AND_REPAIR",
            owner_code="v4_repair_loop.py::classify_playwright_failure",
            failure_code="LIVE_PAGEERROR_APP_BUG" if is_pe else "LIVE_HTTP_5XX_APP_BUG",
            pageerror_details=first_sig if is_pe else None,
            repair_rounds_used=int(loop_res.get("repair_rounds_used") or 0),
        )
    elif final_verdict == "FAILED_AST":
        _finalize_autopsy(
            passed=False,
            first_failed_agent="EMITTER_AND_REPAIR",
            owner_code="v4_repair_loop.py::run_v4_verify_and_repair_loop",
            failure_code="AST_VIOLATION",
            repair_rounds_used=int(loop_res.get("repair_rounds_used") or 0),
        )
    elif final_verdict == "SURVIVED":
        _finalize_autopsy(
            passed=False,
            first_failed_agent="ABLATION_GATE",
            owner_code="standalone_ablation_gate.py::run_standalone_ablation_gate",
            failure_code="GATE_MUTANT_SURVIVED",
            repair_rounds_used=int(loop_res.get("repair_rounds_used") or 0),
        )
    elif final_verdict == "INFRA_ERROR":
        _finalize_autopsy(
            passed=False,
            first_failed_agent="ABLATION_GATE",
            owner_code="standalone_ablation_gate.py::run_standalone_ablation_gate",
            failure_code="GATE_BASELINE_TIMEOUT",
            repair_rounds_used=int(loop_res.get("repair_rounds_used") or 0),
        )
    else:
        _finalize_autopsy(
            passed=False,
            first_failed_agent="EMITTER_AND_REPAIR",
            owner_code="v4_repair_loop.py::run_v4_verify_and_repair_loop",
            failure_code="PLAYWRIGHT_REPLAY_FAILED",
            repair_rounds_used=int(loop_res.get("repair_rounds_used") or 0),
        )

    (run_dir / "v4_verdict.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return final_rc, summary

