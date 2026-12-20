"""Unit tests for Stage-2 TestIR locator grounding, visibility scoping, secret binding, and region propagation."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from schemas.test_plan_ir import (
    ActionKind,
    ActionRole,
    ActionStepIR,
    AssertionIR,
    AssertionKind,
    ContainerScopeIR,
    FrameSelectorIR,
    LocatorChainIR,
    MatchMode,
    PomMethodIR,
    ProvenanceTag,
    SpecCallIR,
    TestPlanIR,
    ValueSourceKind,
)
from utils.locator_parser import (
    parse_captured_locator,
    parse_raw_locator_expr,
    serialize_parsed_locator,
)
from utils.locator_resolver import (
    classify_action_value_binding,
    classify_assertion_region,
    disambiguate_locator_with_visibility,
    extract_step_region_metadata,
    resolve_unnamed_control_locator,
)


def test_unnamed_combobox_resolution_ladder_and_safe_landmarks():
    # 1. test_id outranks placeholder/label/title
    loc_tid = resolve_unnamed_control_locator(
        {"role": "combobox", "test_id": "search-combo", "placeholder": "Search", "title": "Find"},
        "searchCombo",
        [],
    )
    assert loc_tid is not None
    assert loc_tid.match_mode == MatchMode.TEST_ID
    assert loc_tid.value == "search-combo"

    # 2. field.placeholder resolves when direct placeholder is absent
    loc_ph = resolve_unnamed_control_locator(
        {"role": "combobox", "field": "{'placeholder': 'Search items', 'label': 'combobox'}"},
        "searchCombo",
        [],
    )
    assert loc_ph is not None
    assert loc_ph.match_mode == MatchMode.PLACEHOLDER_EXACT
    assert loc_ph.value == "Search items"

    # 3. label outranks title (skipping echoed role name)
    loc_lbl = resolve_unnamed_control_locator(
        {"role": "combobox", "label": "Country selector", "title": "Pick country"},
        "countryCombo",
        [],
    )
    assert loc_lbl is not None
    assert loc_lbl.match_mode == MatchMode.LABEL_EXACT
    assert loc_lbl.value == "Country selector"

    # 4. title resolves via MatchMode.TITLE_EXACT
    loc_title = resolve_unnamed_control_locator(
        {"role": "combobox", "title": "Price minimum"},
        "priceCombo",
        [],
    )
    assert loc_title is not None
    assert loc_title.match_mode == MatchMode.TITLE_EXACT
    assert loc_title.value == "Price minimum"

    # 5. Unique safe landmark (`search`) scopes unnamed combobox cleanly
    loc_lm = resolve_unnamed_control_locator(
        {"role": "combobox", "landmark": {"role": "search", "name": ""}},
        "searchCombo",
        [],
        snapshot_records=[["combobox", "", "search", ""]],
    )
    assert loc_lm is not None
    assert loc_lm.container is not None
    assert loc_lm.container.role == "search"
    assert loc_lm.match_mode == MatchMode.NONE

    # 6. Unnamed `form` MUST be rejected at schema level, and non-unique unnamed `navigation` rejected by resolver
    with pytest.raises(ValidationError):
        ContainerScopeIR(role="form", match_mode=MatchMode.NONE)

    loc_nav_nonunique = resolve_unnamed_control_locator(
        {"role": "combobox", "landmark": {"role": "navigation", "name": ""}},
        "badNavCombo",
        [],
        snapshot_records=[["link", "A", "navigation", ""], ["link", "B", "navigation", ""]],
    )
    assert loc_nav_nonunique is None

    loc_form = resolve_unnamed_control_locator(
        {"role": "combobox", "landmark": {"role": "form", "name": ""}},
        "badFormCombo",
        [],
    )
    assert loc_form is None

    # 7. Genuinely unidentifiable naked role still rejected by LocatorChainIR Rule 13
    with pytest.raises(ValidationError):
        LocatorChainIR(property_name="nakedCombo", role="combobox", match_mode=MatchMode.NONE)

    # 8. Iframe-scoped unnamed combobox is valid
    loc_frame = resolve_unnamed_control_locator(
        {"role": "combobox", "name": "combobox"},
        "frameCombo",
        [FrameSelectorIR(selector="iframe", nth_index=0)],
    )
    assert loc_frame is not None
    assert len(loc_frame.frames) == 1
    assert loc_frame.match_mode == MatchMode.NONE


def test_visibility_disambiguation_emitter_and_parser_roundtrip(tmp_path: Path):
    # 1. Landmark scoping preferred over .nth(0) when duplicate matches exist across regions
    loc_dup = LocatorChainIR(property_name="signInLink", role="link", match_mode=MatchMode.EXACT, value="Log In")
    snap_nodes = [
        {"role": "link", "name": "Log In", "landmark_role": "banner"},
        {"role": "link", "name": "Log In", "landmark_role": "contentinfo"},
    ]
    disambiguate_locator_with_visibility(loc_dup, snap_nodes, is_negative_assertion=False)
    assert loc_dup.container is not None
    assert loc_dup.container.role == "banner"
    assert loc_dup.nth_index is None

    # 2. Positive text locator with .nth(0) gets visible_only=True; negative assertion does NOT
    loc_pos = LocatorChainIR(property_name="summaryText", match_mode=MatchMode.TEXT_SUBSTRING, value="Workspace Ready", nth_index=0)
    disambiguate_locator_with_visibility(loc_pos, [], is_negative_assertion=False)
    assert loc_pos.visible_only is True

    loc_neg = LocatorChainIR(property_name="removedText", match_mode=MatchMode.TEXT_SUBSTRING, value="Old Row", nth_index=0)
    disambiguate_locator_with_visibility(loc_neg, [], is_negative_assertion=True)
    assert loc_neg.visible_only is False

    # 3. locator_parser.py round-trips getByTitle and .filter({ visible: true }).nth(0)
    parsed_title = parse_raw_locator_expr("getByTitle('Minimum price', { exact: true }).filter({ visible: true }).nth(0)")
    assert parsed_title is not None
    assert parsed_title.method == "getByTitle"
    assert parsed_title.visible_only is True
    assert parsed_title.trailing_index == 0
    assert serialize_parsed_locator(parsed_title, include_index=True) == 'getByTitle("Minimum price", { exact: true }).filter({ visible: true }).nth(0)'

    chain_ir = parse_captured_locator("getByText('Workspace Ready').filter({ visible: true }).nth(0)", "summaryText")
    assert chain_ir is not None
    assert chain_ir.visible_only is True
    assert chain_ir.nth_index == 0

    # 4. ts_emitter.js emits .filter({ visible: true }) BEFORE .nth(0) and emits getByTitle
    ir = TestPlanIR(
        module_name="visibility_smoke",
        pom_class_name="VisibilitySmokePage",
        pom_instance_name="visibilitySmokePage",
        test_title="Visibility emitter smoke",
        base_url_fallback="/",
        locators=[
            loc_pos,
            LocatorChainIR(property_name="priceTitle", match_mode=MatchMode.TITLE_EXACT, value="Min Price"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeStep1",
                steps=[ActionStepIR(kind=ActionKind.CLICK, target_property="priceTitle")],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="/"),
            SpecCallIR(step_type="pom_call", pom_method="executeStep1"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify Workspace Ready is visible",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="summaryText",
                ),
            ),
        ],
    )
    ir_path = tmp_path / "ir.json"
    pom_out = tmp_path / "pages" / "visibilitySmokePage.ts"
    spec_out = tmp_path / "tests" / "visibility_smoke.spec.ts"
    ir_path.write_text(ir.model_dump_json(indent=2), encoding="utf-8")
    res = subprocess.run(
        ["node", "validators/ts_emitter.js", str(ir_path), str(pom_out), str(spec_out)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.returncode == 0
    pom_src = pom_out.read_text(encoding="utf-8")
    assert '.getByText("Workspace Ready").filter({ visible: true }).nth(0)' in pom_src
    assert '.getByTitle("Min Price", { exact: true })' in pom_src


def test_authoritative_secret_vs_search_query_binding():
    # Login step -> SECRET_ENV + explicit env var
    login_step = {
        "credential_env": "TEST_USERNAME",
        "value": "${ENV:TEST_USERNAME}",
        "target": {"role": "textbox", "name": "Username"},
    }
    src_login, env_login = classify_action_value_binding(login_step, ActionRole.LOGIN_SETUP)
    assert src_login == ValueSourceKind.SECRET_ENV
    assert env_login == "TEST_USERNAME"

    # Post-login table filter step -> SEARCH_QUERY + secret_env_var=None
    filter_step = {
        "value": "OperatorOne",
        "reason": "Filter the table by Username",
        "target": {"role": "textbox", "name": "Username"},
    }
    src_filter, env_filter = classify_action_value_binding(filter_step, ActionRole.BUSINESS_MUTATION)
    assert src_filter == ValueSourceKind.SEARCH_QUERY
    assert env_filter is None


def test_stage1_region_metadata_propagates_to_assertion_scope():
    step = {
        "rendered_text_delta": {
            "target_region": "block_1",
            "same_region_added": ["ALL PRODUCTS", "Widget Alpha"],
            "other_region_added": ["(5) SidebarBrand"],
            "by_region": {
                "complementary": {"added": ["(5) SidebarBrand"], "removed": []},
                "main": {"added": ["ALL PRODUCTS", "Widget Alpha"], "removed": []},
            },
        }
    }
    meta = extract_step_region_metadata(step)
    assert meta["target_region"] == "block_1"

    scope_same, src_same = classify_assertion_region("Widget Alpha", meta)
    assert scope_same == "same_region"
    assert src_same == "block_1"

    scope_other, src_other = classify_assertion_region("(5) SidebarBrand", meta)
    assert scope_other == "other_region"
    assert src_other == "complementary"
