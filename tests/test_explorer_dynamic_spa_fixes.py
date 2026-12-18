import json

from agents.explorer_v2.ledger import compute_state_fingerprint
from agents.explorer_v2.perception import LosslessPerception


def test_fingerprint_handles_tristate_none_and_bool_on_duplicate_role_name():
    snap = '- combobox "Movie" [ref=c1]\n- combobox "Movie" [ref=c2]\n'

    fp_none_true = compute_state_fingerprint(
        "https://example.test/movies",
        snap,
        [
            {"role": "combobox", "name": "Movie", "checked": None, "expanded": None, "selected": None},
            {"role": "combobox", "name": "Movie", "checked": False, "expanded": True, "selected": None},
        ],
    )
    fp_false_true = compute_state_fingerprint(
        "https://example.test/movies",
        snap,
        [
            {"role": "combobox", "name": "Movie", "checked": None, "expanded": False, "selected": None},
            {"role": "combobox", "name": "Movie", "checked": False, "expanded": True, "selected": None},
        ],
    )
    fp_true_true = compute_state_fingerprint(
        "https://example.test/movies",
        snap,
        [
            {"role": "combobox", "name": "Movie", "checked": None, "expanded": True, "selected": None},
            {"role": "combobox", "name": "Movie", "checked": True, "expanded": True, "selected": None},
        ],
    )

    assert fp_none_true.control_states_hash != fp_false_true.control_states_hash
    assert fp_false_true.control_states_hash != fp_true_true.control_states_hash
    assert fp_none_true.control_states_hash != fp_true_true.control_states_hash


def test_perception_skips_non_clickable_generic_parent_with_cursor_pointer_children():
    snapshot = (
        "- generic [ref=e229]:\n"
        "  - generic [ref=e230] [cursor=pointer]: Test\n"
        "  - generic [ref=e231] [cursor=pointer]: Git\n"
    )
    perception = LosslessPerception(None, "https://example.test/app")
    controls = perception.parse_controls(snapshot, "https://example.test/app")

    by_ref = {c["ref"]: c for c in controls}
    assert "e230" in by_ref
    assert by_ref["e230"]["name"] == "Test"
    assert "e231" in by_ref
    assert by_ref["e231"]["name"] == "Git"
    assert "e229" not in by_ref


def test_compact_workflow_trace_compacts_oversized_snapshots_within_budget():
    from schemas import ControlSnapshot
    from utils.trace_synthesis import compact_workflow_trace

    filler_lines = "\n".join(f'- text "Noise line {i} {"x" * 60}"' for i in range(400))
    snap_before = '- button "Submit" [ref=b1]\n' + filler_lines + "\n"
    snap_after = '- button "Submit" [ref=b1]\n- status "Saved"\n' + filler_lines + "\n"
    after_cs = [
        ControlSnapshot(
            key="Notes",
            tag="input",
            input_type="text",
            role="textbox",
            accessible_name="Notes",
            dom_value="Hello",
            role_index=0,
        ).model_dump()
    ]
    observations = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "actions": [
            {
                "sequence": 1,
                "action": {
                    "action": "click",
                    "observation_mode": "interactive",
                    "target_id": 0,
                    "intent_quote": "Submit",
                    "reason": "Click submit",
                    "outcome_ids": ["O1"],
                },
                "target": {"role": "button", "name": "Submit", "ref": "b1"},
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "before_url": "https://example.test/app",
                "after_url": "https://example.test/app",
                "observed_at": "2026-12-14T00:00:00Z",
                # One enormous rendered line checks per-item compaction; row-count
                # truncation alone would still leave synthesis over its budget.
                "before_rendered": json.dumps({"text": "\n".join(f"Line {i} {'x' * 5000}" for i in range(400)), "controls": []}),
                "after_rendered": json.dumps({"text": "\n".join(f"Updated {i} {'y' * 5000}" for i in range(400)), "controls": []}),
                "after_control_states": after_cs,
            }
        ],
    }

    compact = compact_workflow_trace(observations, max_characters=12000)
    assert len(compact["actions"]) == 1
    assert compact["actions"][0]["target"]["name"] == "Submit"
    assert compact["actions"][0]["after_control_states"] == after_cs


def test_outcome_selection_deprioritizes_preexisting_heading_over_post_action_delta():
    from schemas import ControlSnapshot
    from schemas.test_plan_ir import AssertionKind
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    snap_before = (
        '- main:\n'
        '  - heading "Workspace Dashboard" [level=1]\n'
        '  - textbox "Note" [ref=n1]\n'
        '  - button "Save" [ref=b1]\n'
    )
    snap_after = (
        '- main:\n'
        '  - heading "Workspace Dashboard" [level=1]\n'
        '  - textbox "Note" [ref=n1]: Ready\n'
        '  - button "Save" [ref=b1]\n'
        '  - status "Changes saved" [ref=s1]\n'
    )
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "before_url": "https://example.test/dashboard",
                "after_url": "https://example.test/dashboard",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {"role": "button", "name": "Save"},
                "before_control_states": [
                    ControlSnapshot(
                        key="Note",
                        tag="input",
                        input_type="text",
                        role="textbox",
                        accessible_name="Note",
                        dom_value="",
                        container_role="main",
                        role_index=0,
                    ).model_dump()
                ],
                "after_control_states": [
                    ControlSnapshot(
                        key="Note",
                        tag="input",
                        input_type="text",
                        role="textbox",
                        accessible_name="Note",
                        dom_value="Ready",
                        container_role="main",
                        role_index=0,
                    ).model_dump()
                ],
            }
        ],
    }

    ir = compile_trace_to_test_plan_ir(
        module_name="workspace_dashboard",
        class_name="WorkspaceDashboardPage",
        test_title="Save dashboard note",
        compact_trace=compact_trace,
        workflow_outcomes=[
            {
                "id": "O1",
                "outcome": "Verify Workspace Dashboard shows Changes saved",
                "assertion_required": True,
            }
        ],
    )
    assertions = [c.assertion for c in ir.spec_flow if c.assertion is not None]
    loc_by_prop = {l.property_name: l for l in ir.locators}
    # Must NOT assert the unchanged pre-existing heading "Workspace Dashboard"
    assert not any(
        a.target_property
        and loc_by_prop.get(a.target_property)
        and loc_by_prop[a.target_property].role == "heading"
        and loc_by_prop[a.target_property].value == "Workspace Dashboard"
        for a in assertions
    )
    # Must assert a genuine post-action delta (e.g. "Changes saved" or Note="Ready")
    assert any(
        (a.expected_value in ("Changes saved", "Ready"))
        or (a.target_property and loc_by_prop.get(a.target_property) and loc_by_prop[a.target_property].value == "Changes saved")
        for a in assertions
    )


def test_explorer_v2_surfaces_internal_exception_type_and_origin():
    import asyncio
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    class _ExplodingMCP:
        async def call_tool(self, name: str, args: dict):
            raise KeyError("simulated_internal_bug")

    explorer = FlowExplorerV2Runner(
        mcp=_ExplodingMCP(),
        base_url="https://example.test/",
        decision_fn=lambda _prompt, _schema: "{}",
    )
    res = asyncio.run(explorer.run(module="boom", intent="Click submit"))
    assert res["status"] == "gap"
    assert "KeyError" in (res.get("gap") or "")
    assert ".py:" in (res.get("gap") or "")
