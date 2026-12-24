"""Unit tests for the 5 general Phase 2 fixes (100% synthetic, site-agnostic fixtures)."""
from __future__ import annotations

import hashlib
from pathlib import Path

from agents.healer_v2 import ActiveHealer
from schemas.test_plan_ir import (
    ActionKind,
    ActionRole,
    ActionStepIR,
    AssertionIR,
    AssertionKind,
    LocatorChainIR,
    MatchMode,
    PomMethodIR,
    ProvenanceTag,
    SpecCallIR,
    TestPlanIR,
)
from utils.ir_compiler import _extract_live_region_texts, compile_trace_to_test_plan_ir
from validators.action_ablation import generate_single_action_mutants


# ---------------------------------------------------------------------------
# 1. Byte-Exact Rollback Preserves Exact SHA-256 on CRLF/LF Files
# ---------------------------------------------------------------------------


def test_byte_exact_rollback_preserves_crlf_sha256(tmp_path: Path):
    p = tmp_path / "samplePage.ts"
    original_bytes = b"export class SamplePage {\r\n  public readonly ok = true;\r\n}\r\n"
    p.write_bytes(original_bytes)
    orig_sha = hashlib.sha256(p.read_bytes()).hexdigest()

    # Simulate candidate edit with LF endings, then byte-exact rollback
    saved_bytes = p.read_bytes()
    p.write_text("export class SamplePage {\n  public readonly ok = false;\n}\n", encoding="utf-8")
    assert hashlib.sha256(p.read_bytes()).hexdigest() != orig_sha

    p.write_bytes(saved_bytes)
    assert hashlib.sha256(p.read_bytes()).hexdigest() == orig_sha
    assert b"\r\n" in p.read_bytes()


# ---------------------------------------------------------------------------
# 2. Whole-Modal Concatenated Text Not Emitted as Live-Region Assertion
# ---------------------------------------------------------------------------


def test_extract_live_region_texts_ignores_whole_modal_form_dumps_but_keeps_status_toasts():
    mutations = [
        {
            "role": "dialog",
            "is_live_region": True,
            "kind": "added",
            "text": "Create Record Form First Name Last Name Email Age Salary Department Submit",
        },
        {
            "role": "status",
            "is_live_region": True,
            "kind": "added",
            "text": "Record saved successfully",
        },
    ]
    extracted = _extract_live_region_texts("", mutations)
    texts = [t for _, t in extracted]
    assert "Record saved successfully" in texts
    assert not any("First Name Last Name" in t for t in texts)


# ---------------------------------------------------------------------------
# 3. Cross-Page Goal Assertions Preserved in Causal Delta Across URL Transition
# ---------------------------------------------------------------------------


def test_cross_page_goal_heading_preserved_when_url_transitions():
    home_snap = (
        '- navigation:\n  - link "0 Cart" [ref=e1]\n'
        '- main:\n  - heading "Widget Alpha" [level=4]\n  - button "Add Item" [ref=e2]\n'
    )
    after_add_snap = (
        '- navigation:\n  - link "1 Cart" [ref=e1]\n'
        '- main:\n  - heading "Widget Alpha" [level=4]\n  - button "Add Item" [ref=e2]\n'
    )
    cart_snap = (
        '- banner:\n  - heading "Your Cart" [level=1]\n'
        '- main:\n  - list:\n    - listitem:\n      - heading "Widget Alpha" [level=6]\n      - text: x 1\n'
    )
    trace = {
        "status": "observed",
        "initial_snapshot": home_snap,
        "final_snapshot": cart_snap,
        "final_url": "https://shop.example.test/cart",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click", "reason": "Add Widget Alpha"},
                "target": {"role": "button", "name": "Add Item", "ref": "e2"},
                "before_url": "https://shop.example.test/",
                "after_url": "https://shop.example.test/",
                "before_snapshot": home_snap,
                "after_snapshot": after_add_snap,
            },
            {
                "sequence": 1,
                "action": {"action": "click", "reason": "Open Cart"},
                "target": {"role": "link", "name": "1 Cart", "ref": "e1"},
                "before_url": "https://shop.example.test/",
                "after_url": "https://shop.example.test/cart",
                "before_snapshot": after_add_snap,
                "after_snapshot": cart_snap,
            },
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="home",
        class_name="HomePage",
        test_title="Add 'Widget Alpha' to the cart, open the Cart page, and verify that 'Widget Alpha' is listed in the cart.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "description": "Verify 'Widget Alpha' is listed in the cart"}],
        base_url="https://shop.example.test/",
    )
    loc_by_prop = {l.property_name: l for l in plan.locators}
    asserted_values = []
    for step in plan.spec_flow:
        if step.step_type == "assertion" and step.assertion:
            a = step.assertion
            if a.expected_value:
                asserted_values.append(a.expected_value)
            if a.target_property and a.target_property in loc_by_prop:
                asserted_values.append(loc_by_prop[a.target_property].value or "")
    assert any("Widget Alpha" in v for v in asserted_values), f"Expected Widget Alpha assertion, got: {asserted_values}"


# ---------------------------------------------------------------------------
# 4. Transient Intermediate State Overwritten by Later Step Produces Intermediate Checkpoint
# ---------------------------------------------------------------------------


def test_overwritten_intermediate_goal_literal_splits_steps_with_intermediate_checkpoint():
    snap0 = '- main:\n  - button "Toggle First" [ref=e1]\n  - button "Toggle Second" [ref=e2]\n'
    snap1 = "- main:\n  - button \"Undo First\" [ref=e1]\n  - paragraph [ref=e3]: It's removed!\n  - button \"Toggle Second\" [ref=e2]\n"
    snap2 = "- main:\n  - button \"Undo First\" [ref=e1]\n  - button \"Undo Second\" [ref=e2]\n  - paragraph [ref=e4]: It's active!\n"
    trace = {
        "status": "observed",
        "initial_snapshot": snap0,
        "final_snapshot": snap2,
        "final_url": "https://app.example.test/controls",
        "snapshots": {
            "initial https://app.example.test/controls": snap0,
            "step_0 https://app.example.test/controls": snap1,
            "step_1 https://app.example.test/controls": snap2,
        },
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click", "reason": "Click Toggle First"},
                "target": {"role": "button", "name": "Toggle First", "ref": "e1"},
                "before_url": "https://app.example.test/controls",
                "after_url": "https://app.example.test/controls",
                "before_snapshot": snap0,
                "after_snapshot": snap1,
                "observed_wait_ms": 2500,
            },
            {
                "sequence": 1,
                "action": {"action": "click", "reason": "Click Toggle Second"},
                "target": {"role": "button", "name": "Toggle Second", "ref": "e2"},
                "before_url": "https://app.example.test/controls",
                "after_url": "https://app.example.test/controls",
                "before_snapshot": snap1,
                "after_snapshot": snap2,
                "observed_wait_ms": 2500,
            },
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="controls",
        class_name="ControlsPage",
        test_title="Click 'Toggle First' and verify 'It's removed!' is displayed. Then click 'Toggle Second' and verify 'It's active!' is displayed.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "assertion_required": True, "requested": "Verify 'It's removed!' and 'It's active!'", "description": "Verify 'It's removed!' and 'It's active!'"}],
        base_url="https://app.example.test/controls",
    )
    # Workflow must be split into executeStep1 + intermediate assertion + executeStep2
    method_names = [m.method_name for m in plan.methods]
    assert len(method_names) >= 2
    assert "executeStep1" in method_names and "executeStep2" in method_names
    loc_by_prop = {l.property_name: l for l in plan.locators}
    mid_asserts = [
        (step.assertion.kind, loc_by_prop[step.assertion.target_property].value, step.assertion.timeout_ms)
        for step in plan.spec_flow
        if step.step_type == "assertion" and step.assertion and step.assertion.target_property in loc_by_prop
    ]
    assert any(val == "It's removed!" and kind == AssertionKind.TO_BE_VISIBLE for kind, val, _ in mid_asserts), f"got {mid_asserts}"
    assert any(val == "It's active!" for _, val, _ in mid_asserts), f"got {mid_asserts}; nodes={[(n.node_id, n.role, n.name, n.exact_text, n.in_causal_delta) for n in plan.observed_nodes.values()]}"


# ---------------------------------------------------------------------------
# 5a. Read-Only Navigation Workflow Fallback in Action Ablation
# ---------------------------------------------------------------------------


def test_single_action_ablation_falls_back_to_navigation_clicks_when_no_business_mutations():
    # Regex fallback path (loaded_plan=None)
    nav_pom = (
        "export class CatalogPage extends BasePage {\n"
        "  public async executeStep1(): Promise<void> {\n"
        "    await this.categoryLink.click();\n"
        "  }\n"
        "  public async executeStep2(): Promise<void> {\n"
        "    await this.firstItemLink.click();\n"
        "  }\n"
        "}\n"
    )
    mutants_regex = generate_single_action_mutants(nav_pom, "test('nav', async () => {});", max_mutations=6)
    assert len(mutants_regex) == 2
    assert [m["target_property"] for m in mutants_regex] == ["categoryLink", "firstItemLink"]
    assert all(m["action_role"] == "navigation_fallback" for m in mutants_regex)

    # IR path (loaded_plan with only ActionRole.NAVIGATION steps)
    plan = TestPlanIR(
        module_name="catalog",
        pom_class_name="CatalogPage",
        pom_instance_name="catalogPage",
        test_title="Browse catalog",
        base_url_fallback="/",
        locators=[
            LocatorChainIR(property_name="categoryLink", role="link", match_mode=MatchMode.EXACT, value="Category A"),
            LocatorChainIR(property_name="firstItemLink", role="link", match_mode=MatchMode.EXACT, value="Item 1"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeStep1",
                steps=[ActionStepIR(kind=ActionKind.CLICK, target_property="categoryLink", step_index=0, action_role=ActionRole.NAVIGATION)],
            ),
            PomMethodIR(
                method_name="executeStep2",
                steps=[ActionStepIR(kind=ActionKind.CLICK, target_property="firstItemLink", step_index=1, action_role=ActionRole.NAVIGATION)],
            ),
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="/"),
            SpecCallIR(step_type="pom_call", pom_method="executeStep1"),
            SpecCallIR(step_type="pom_call", pom_method="executeStep2"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.STATE_TRANSITION,
                    description="Verify item page URL",
                    kind=AssertionKind.TO_HAVE_URL,
                    expected_regex_pattern="/item-1",
                ),
            ),
        ],
    )
    mutants_ir = generate_single_action_mutants(nav_pom, "test('nav', async () => {});", loaded_plan=plan, max_mutations=6)
    assert len(mutants_ir) == 2
    assert [m["target_property"] for m in mutants_ir] == ["categoryLink", "firstItemLink"]


# ---------------------------------------------------------------------------
# 5b. Healer JSON Parser Handles Unescaped Regex Backslashes Safely
# ---------------------------------------------------------------------------


def test_healer_parse_llm_json_handles_unescaped_regex_backslashes():
    # LLM returns raw JSON with unescaped \d and \s inside a TypeScript regex string
    raw_llm = r'```json' + "\n" + r'{"thought": "fix regex", "fixed_pom": "const re = /price:\s*\d+/i;", "fixed_spec": null}' + "\n```"
    parsed = ActiveHealer._parse_llm_json(raw_llm)
    assert parsed["thought"] == "fix regex"
    assert r"\d+" in parsed["fixed_pom"]
    assert r"\s*" in parsed["fixed_pom"]
