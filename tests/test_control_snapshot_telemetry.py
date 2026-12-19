import asyncio
import json

import pytest
from pydantic import ValidationError

from agents.explorer_v2.perception import LosslessPerception
from schemas import ControlSnapshot, WorkflowActionObservation, WorkflowActionPlan
from utils.ir_compiler import compile_trace_to_test_plan_ir
from utils.trace_synthesis import compact_workflow_trace


def test_control_snapshot_strict_validation_and_observation_round_trip():
    spin = ControlSnapshot(
        key="Quantity",
        tag="input",
        input_type="number",
        role="spinbutton",
        accessible_name="Quantity",
        dom_value="42",
        role_index=0,
    )
    combo = ControlSnapshot(
        key="Dropdown",
        tag="select",
        input_type="select-one",
        role="combobox",
        accessible_name="Dropdown",
        dom_value="2",
        selected_label="Option 2",
        role_index=0,
    )
    chk = ControlSnapshot(
        key="input_2",
        tag="input",
        input_type="checkbox",
        role="checkbox",
        accessible_name="",
        dom_value="on",
        checked=True,
        role_index=0,
    )

    with pytest.raises(ValidationError):
        ControlSnapshot(key="x", tag="input", role="textbox", unknown_extra="bad")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        ControlSnapshot(key="x", tag="input", role="textbox", role_index=-1)

    plan = WorkflowActionPlan(
        action="type",
        observation_mode="interactive",
        target_id=0,
        text="42",
        intent_quote="Enter 42",
        reason="Fill spinbutton",
        outcome_ids=["O1"],
    )
    obs = WorkflowActionObservation(
        sequence=0,
        action=plan,
        target={"role": "spinbutton", "name": "Quantity", "ref": "s1"},
        before_snapshot='- spinbutton "Quantity" [ref=s1]',
        after_snapshot='- spinbutton "Quantity" [ref=s1]: 42',
        before_url="https://example.test/form",
        after_url="https://example.test/form",
        observed_at="2026-12-14T00:00:00Z",
        before_control_states=[combo],
        after_control_states=[spin, combo, chk],
    )
    dumped = obs.model_dump()
    restored = WorkflowActionObservation.model_validate(dumped)
    assert len(restored.before_control_states) == 1
    assert restored.before_control_states[0].selected_label == "Option 2"
    assert len(restored.after_control_states) == 3
    assert restored.after_control_states[0].role == "spinbutton"
    assert restored.after_control_states[1].dom_value == "2"
    assert restored.after_control_states[2].accessible_name == ""
    assert restored.after_control_states[2].checked is True
    assert restored.after_control_states[2].role_index == 0


def test_lossless_perception_probe_populates_control_states_and_keeps_input_values():
    class _FakeMCP:
        async def call_tool(self, name: str, args: dict):
            if name == "browser_snapshot":
                return '- Page URL: https://example.test/form\n- combobox "Dropdown" [ref=c1]\n'
            if name == "browser_evaluate":
                payload = {
                    "values": {"Dropdown": "2"},
                    "invalid": {},
                    "loading": False,
                    "network_busy": False,
                    "pending_requests": 0,
                    "page_info": {"viewport_width": 1280, "viewport_height": 720},
                    "select_options": {},
                    "transient_events": [],
                    "control_states": [
                        {
                            "key": "Dropdown",
                            "tag": "select",
                            "input_type": "select-one",
                            "role": "combobox",
                            "accessible_name": "Dropdown",
                            "dom_value": "2",
                            "selected_label": "Option 2",
                            "checked": None,
                            "disabled": False,
                            "visible": True,
                            "container_role": "form",
                            "container_name": "",
                            "role_index": 0,
                        }
                    ],
                }
                return f"### Result\n{json.dumps(payload)}"
            return ""

    perception = LosslessPerception(_FakeMCP(), "https://example.test/form")
    state = asyncio.run(perception.observe("https://example.test/form", include_rendered=True))
    assert state.input_values == {"Dropdown": "2"}
    assert len(state.control_states) == 1
    assert state.control_states[0]["role"] == "combobox"
    assert state.control_states[0]["selected_label"] == "Option 2"
    assert state.control_states[0]["dom_value"] == "2"


def test_trace_synthesis_and_ir_compiler_preserve_control_states_metadata():
    snap_before = '- spinbutton "Quantity" [ref=q1]\n'
    snap_after = '- spinbutton "Quantity" [ref=q1]: 42\n'
    before_cs = ControlSnapshot(
        key="Quantity",
        tag="input",
        input_type="number",
        role="spinbutton",
        accessible_name="Quantity",
        dom_value="",
        role_index=0,
    ).model_dump()
    after_cs = ControlSnapshot(
        key="Quantity",
        tag="input",
        input_type="number",
        role="spinbutton",
        accessible_name="Quantity",
        dom_value="42",
        role_index=0,
    ).model_dump()

    observations = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": {
                    "action": "type",
                    "observation_mode": "interactive",
                    "target_id": 0,
                    "text": "42",
                    "intent_quote": "Enter 42",
                    "reason": "Fill quantity",
                    "outcome_ids": ["O1"],
                },
                "target": {"role": "spinbutton", "name": "Quantity", "ref": "q1"},
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "before_url": "https://example.test/form",
                "after_url": "https://example.test/form",
                "observed_at": "2026-12-14T00:00:00Z",
                "before_input_values": {"Quantity": ""},
                "after_input_values": {"Quantity": "42"},
                "before_control_states": [before_cs],
                "after_control_states": [after_cs],
            }
        ],
    }

    compact = compact_workflow_trace(observations)
    assert len(compact["actions"]) == 1
    assert compact["actions"][0]["before_control_states"] == [before_cs]
    assert compact["actions"][0]["after_control_states"] == [after_cs]

    ir = compile_trace_to_test_plan_ir(
        module_name="qty_form",
        class_name="QtyFormPage",
        test_title="Fill quantity spinbutton",
        compact_trace=compact,
    )
    assert ir.module_name == "qty_form"


def test_typed_dispatch_spinbutton_emits_spinbutton_role_and_skips_boolean_textbox(tmp_path):
    from schemas.test_plan_ir import AssertionKind
    from utils.ir_compiler import emit_test_plan_to_files

    snap_before = (
        '- main:\n'
        '  - button "Apply" [ref=b1]\n'
        '  - spinbutton "Quantity for Item" [ref=s1]\n'
        '  - checkbox "Agree" [ref=c1]\n'
    )
    snap_after = (
        '- main:\n'
        '  - button "Apply" [ref=b1]\n'
        '  - spinbutton "Quantity for Item" [ref=s1]: 1\n'
        '  - checkbox "Agree" [checked] [ref=c1]\n'
    )
    before_cs = [
        ControlSnapshot(
            key="Quantity for Item",
            tag="input",
            input_type="number",
            role="spinbutton",
            accessible_name="Quantity for Item",
            dom_value="0",
            container_role="main",
            role_index=0,
        ).model_dump(),
        ControlSnapshot(
            key="Agree",
            tag="input",
            input_type="checkbox",
            role="checkbox",
            accessible_name="Agree",
            dom_value="on",
            checked=False,
            container_role="main",
            role_index=0,
        ).model_dump(),
    ]
    after_cs = [
        ControlSnapshot(
            key="Quantity for Item",
            tag="input",
            input_type="number",
            role="spinbutton",
            accessible_name="Quantity for Item",
            dom_value="1",
            container_role="main",
            role_index=0,
        ).model_dump(),
        ControlSnapshot(
            key="Agree",
            tag="input",
            input_type="checkbox",
            role="checkbox",
            accessible_name="Agree",
            dom_value="on",
            checked=True,
            container_role="main",
            role_index=0,
        ).model_dump(),
    ]
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "before_url": "https://example.test/cart",
                "after_url": "https://example.test/cart",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {"role": "button", "name": "Apply"},
                "before_input_values": {"Quantity for Item": "0", "Agree": "false"},
                "after_input_values": {"Quantity for Item": "1", "Agree": "true"},
                "before_control_states": before_cs,
                "after_control_states": after_cs,
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="spin_cart",
        class_name="SpinCartPage",
        test_title="Update quantity and agree",
        compact_trace=compact_trace,
    )
    assertions = [c.assertion for c in ir.spec_flow if c.assertion is not None]
    assert any(a.kind == AssertionKind.TO_HAVE_VALUE and a.expected_value == "1" for a in assertions)
    assert any(a.kind == AssertionKind.TO_BE_CHECKED and a.negated is False for a in assertions)
    assert not any(a.kind == AssertionKind.TO_HAVE_VALUE and a.expected_value == "true" for a in assertions)

    pom_path = tmp_path / "SpinCartPage.ts"
    spec_path = tmp_path / "spin_cart.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)
    pom_code = pom_path.read_text(encoding="utf-8")
    spec_code = spec_path.read_text(encoding="utf-8")
    assert 'getByRole("spinbutton", { name: "Quantity for Item"' in pom_code
    assert 'toHaveValue("1")' in spec_code
    assert "toBeChecked()" in spec_code


def test_select_option_uses_typed_dom_value_instead_of_option_label(tmp_path):
    from utils.ir_compiler import emit_test_plan_to_files

    snap_before = '- main:\n  - combobox "Dropdown" [ref=d1]\n'
    snap_after = '- main:\n  - combobox "Dropdown" [ref=d1]\n'
    before_cs = [
        ControlSnapshot(
            key="Dropdown",
            tag="select",
            input_type="select-one",
            role="combobox",
            accessible_name="Dropdown",
            dom_value="1",
            selected_label="Option 1",
            container_role="main",
            role_index=0,
        ).model_dump()
    ]
    after_cs = [
        ControlSnapshot(
            key="Dropdown",
            tag="select",
            input_type="select-one",
            role="combobox",
            accessible_name="Dropdown",
            dom_value="2",
            selected_label="Option 2",
            container_role="main",
            role_index=0,
        ).model_dump()
    ]
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "select",
                "option_value": "Option 2",
                "before_url": "https://example.test/dropdown",
                "after_url": "https://example.test/dropdown",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {"role": "combobox", "name": "Dropdown"},
                "before_control_states": before_cs,
                "after_control_states": after_cs,
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="dropdown_page",
        class_name="DropdownPage",
        test_title="Select Option 2",
        compact_trace=compact_trace,
        workflow_outcomes=[
            {"id": "O1", "outcome": "Verify Option 2 is selected in the dropdown", "assertion_required": True}
        ],
    )
    pom_path = tmp_path / "DropdownPage.ts"
    spec_path = tmp_path / "dropdown_page.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)
    spec_code = spec_path.read_text(encoding="utf-8")
    assert 'toHaveValue("2")' in spec_code
    assert 'toHaveValue("Option 2")' not in spec_code


def test_unnamed_native_checkbox_emits_role_checkbox_with_nth_index(tmp_path):
    from utils.ir_compiler import emit_test_plan_to_files

    snap_before = (
        '- main:\n'
        '  - checkbox [ref=c1]\n'
        '  - checkbox [checked] [ref=c2]\n'
    )
    snap_after = (
        '- main:\n'
        '  - checkbox [checked] [ref=c1]\n'
        '  - checkbox [checked] [ref=c2]\n'
    )
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "before_url": "https://example.test/checkboxes",
                "after_url": "https://example.test/checkboxes",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {
                    "role": "checkbox",
                    "name": "checkbox",
                    "observed_count": "2",
                    "observed_index": "0",
                    "landmark": {"role": "main"},
                },
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="checkboxes",
        class_name="CheckboxesPage",
        test_title="Check first checkbox",
        compact_trace=compact_trace,
    )
    pom_path = tmp_path / "CheckboxesPage.ts"
    spec_path = tmp_path / "checkboxes.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)
    pom_code = pom_path.read_text(encoding="utf-8")
    assert 'getByRole("checkbox").nth(0)' in pom_code
    assert "getByText(" not in pom_code


def test_toggle_milestone_respects_check_vs_uncheck_direction():
    from agents.explorer_v2.ledger import MilestoneTracker, StateFingerprint, decompose_workflow_milestones

    tracker = MilestoneTracker(
        decompose_workflow_milestones("Check the first checkbox and uncheck the second checkbox.")
    )
    assert len(tracker.milestones) == 2

    fp0 = StateFingerprint(url="https://example.test/cb", ax_structure_hash="a0", control_states_hash="c0", modal_state_hash="", container_state_hash="k0", digest="d0")
    fp1 = StateFingerprint(url="https://example.test/cb", ax_structure_hash="a1", control_states_hash="c1", modal_state_hash="", container_state_hash="k0", digest="d1")
    fp2 = StateFingerprint(url="https://example.test/cb", ax_structure_hash="a2", control_states_hash="c2", modal_state_hash="", container_state_hash="k0", digest="d2")

    before_c = [
        {"id": 0, "role": "checkbox", "name": "checkbox", "checked": False},
        {"id": 1, "role": "checkbox", "name": "checkbox", "checked": True},
    ]
    mid_c = [
        {"id": 0, "role": "checkbox", "name": "checkbox", "checked": True},
        {"id": 1, "role": "checkbox", "name": "checkbox", "checked": True},
    ]
    after_c = [
        {"id": 0, "role": "checkbox", "name": "checkbox", "checked": True},
        {"id": 1, "role": "checkbox", "name": "checkbox", "checked": False},
    ]

    # Step 1: checking checkbox 1 satisfies ONLY M1 ("Check the first checkbox"), NOT M2 ("uncheck the second checkbox")
    sat1 = tracker.evaluate_post_action(
        action="click",
        target={"role": "checkbox", "name": "checkbox"},
        before_url="https://example.test/cb",
        after_url="https://example.test/cb",
        before_snapshot="- checkbox\n- checkbox [checked]",
        after_snapshot="- checkbox [checked]\n- checkbox [checked]",
        before_controls=before_c,
        after_controls=mid_c,
        before_fp=fp0,
        after_fp=fp1,
    )
    assert sat1 == ["M1"]
    assert len(tracker.pending_milestones()) == 1
    assert "uncheck" in tracker.pending_milestones()[0].clause.lower()

    # Step 2: unchecking checkbox 2 satisfies M2
    sat2 = tracker.evaluate_post_action(
        action="click",
        target={"role": "checkbox", "name": "checkbox"},
        before_url="https://example.test/cb",
        after_url="https://example.test/cb",
        before_snapshot="- checkbox [checked]\n- checkbox [checked]",
        after_snapshot="- checkbox [checked]\n- checkbox",
        before_controls=mid_c,
        after_controls=after_c,
        before_fp=fp1,
        after_fp=fp2,
    )
    assert sat2 == ["M2"]
    assert tracker.pending_milestones() == []
