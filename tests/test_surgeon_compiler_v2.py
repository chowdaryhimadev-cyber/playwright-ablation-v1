import pytest

from utils.ablation_hardener import SnapshotDeltaOracle, classify_ablation_survivor
from utils.pipeline_contracts import (
    AblationGapClass,
    AblationHardeningContext,
    PipelineStage,
    StageFailure,
)
from utils.trace_synthesis import compact_workflow_trace


def test_stage_failure_format_diagnostic_and_to_dict():
    sf = StageFailure(
        stage=PipelineStage.TRACE_SYNTHESIS,
        code="TARGET_BINDING_ERROR",
        message="Action target is not bound to its observed AX state",
        recoverable=False,
        evidence={"module": "tasks", "raw_action_count": 2},
    )
    diag = sf.format_diagnostic()
    assert "trace_synthesis" in diag.lower()
    assert "TARGET_BINDING_ERROR" in diag
    assert "Action target is not bound to its observed AX state" in diag

    d = sf.to_dict()
    assert d["stage"] == "trace_synthesis"
    assert d["code"] == "TARGET_BINDING_ERROR"
    assert d["recoverable"] is False
    assert d["evidence"] == {"module": "tasks", "raw_action_count": 2}


def test_snapshot_delta_oracle_preexisting_value_readback_and_disappeared_rows():
    initial_snap = (
        '- heading "Tasks" [level=2]\n'
        '- textbox "Filter tasks..." [ref=e1]\n'
        '- row "TASK-8782 pixel bug" [ref=r1]\n'
        '- row "TASK-1000 other task" [ref=r2]\n'
    )
    final_snap = (
        '- heading "Tasks" [level=2]\n'
        '- textbox "Filter tasks..." [ref=e1]\n'
        '- row "TASK-8782 pixel bug" [ref=r1]\n'
    )
    oracle = SnapshotDeltaOracle(initial_snap, final_snap)

    assert oracle.is_preexisting_node("heading", "Tasks") is True
    assert oracle.is_preexisting_text("pixel") is True
    assert oracle.should_use_value_readback(
        value="pixel",
        target_property="filterTasksTextbox",
        was_created_earlier=False,
    ) is True
    disappeared = oracle.disappeared_row_texts()
    assert any("TASK-1000" in row for row in disappeared)


def test_classify_ablation_survivor_input_gap_vs_assertion_gap():
    report = {
        "verdict": "SURVIVED",
        "survived_properties": ["tasksHeading"],
    }
    same_snap = '- heading "Tasks" [level=2]\n- row "TASK-1" [ref=r1]\n'
    ctx_input = classify_ablation_survivor(
        report,
        initial_snapshot=same_snap,
        final_snapshot=same_snap,
        attempt=1,
    )
    assert ctx_input.can_harden is False
    assert ctx_input.gap_class == AblationGapClass.INPUT_GAP

    mutated_final = '- heading "Tasks" [level=2]\n'
    ctx_assertion = classify_ablation_survivor(
        report,
        initial_snapshot=same_snap,
        final_snapshot=mutated_final,
        attempt=1,
    )
    assert ctx_assertion.can_harden is True
    assert ctx_assertion.gap_class == AblationGapClass.ASSERTION_GAP
    assert isinstance(ctx_assertion, AblationHardeningContext)


def test_compact_workflow_trace_tier2_verified_and_wrapper_fallback():
    snap = (
        '- generic [ref=w1]:\n'
        '  - checkbox "Accept terms" [ref=c_live]\n'
    )
    # Tier 2 succeeds when ref mismatches but captured_locator_verified="True" and click_wrapper_ref matches
    obs_ok = {
        "actions": [
            {
                "sequence": 1,
                "action": {"action": "click", "target_id": 0, "reason": "test"},
                "observed_at": "2026-12-11T00:00:00Z",
                "before_url": "https://example.test/",
                "after_url": "https://example.test/",
                "before_snapshot": snap,
                "after_snapshot": snap,
                "target": {
                    "role": "checkbox",
                    "name": "Accept terms",
                    "ref": "stale_ref",
                    "captured_locator": "getByRole('checkbox', { name: 'Accept terms' })",
                    "captured_locator_verified": "True",
                    "click_wrapper_ref": "w1",
                    "click_wrapper_role": "generic",
                    "click_wrapper_name": "Accept terms",
                },
            }
        ]
    }
    compact = compact_workflow_trace(obs_ok)
    assert len(compact["actions"]) == 1
    tgt = compact["actions"][0]["target"]
    assert tgt["role"] == "checkbox"
    assert tgt["name"] == "Accept terms"
    assert tgt["click_wrapper_ref"] == "w1"
    assert tgt["click_wrapper_role"] == "generic"
    assert tgt["click_wrapper_name"] == "Accept terms"

    # Unverified and unbound ref must still raise ValueError
    obs_bad = {
        "actions": [
            {
                "sequence": 1,
                "action": {"action": "click", "target_id": 0, "reason": "test"},
                "observed_at": "2026-12-11T00:00:00Z",
                "before_url": "https://example.test/",
                "after_url": "https://example.test/",
                "before_snapshot": snap,
                "after_snapshot": snap,
                "target": {
                    "role": "checkbox",
                    "name": "Accept terms",
                    "ref": "stale_ref",
                },
            }
        ]
    }
    with pytest.raises(ValueError, match="Action target is not bound to its observed AX state"):
        compact_workflow_trace(obs_bad)


def test_should_use_value_readback_true_when_value_only_in_input_node(tmp_path):
    from schemas.test_plan_ir import AssertionKind
    from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files

    initial_snap = '- textbox "Notes" [ref=n1]\n'
    final_snap = '- textbox "Notes" [ref=n1]: Playwright test\n'
    oracle = SnapshotDeltaOracle(initial_snap, final_snap)

    assert oracle.should_use_value_readback(
        value="Playwright test",
        target_property="notesTextbox",
        was_created_earlier=False,
    ) is True

    compact_trace = {
        "status": "observed",
        "initial_snapshot": initial_snap,
        "snapshots": [initial_snap, final_snap],
        "actions": [
            {
                "sequence": 1,
                "action": "type",
                "text": "Playwright test",
                "before_url": "https://example.test/form",
                "after_url": "https://example.test/form",
                "before_snapshot": initial_snap,
                "after_snapshot": final_snap,
                "target": {"role": "textbox", "name": "Notes"},
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="notes_form",
        class_name="NotesFormPage",
        test_title="Fill notes field",
        compact_trace=compact_trace,
    )
    assertions = [c.assertion for c in ir.spec_flow if c.assertion is not None]
    assert any(a.kind == AssertionKind.TO_HAVE_VALUE and a.expected_value == "Playwright test" for a in assertions)

    pom_path = tmp_path / "NotesFormPage.ts"
    spec_path = tmp_path / "notes_form.spec.ts"
    emit_test_plan_to_files(ir, pom_path, spec_path)
    spec_code = spec_path.read_text(encoding="utf-8")
    assert 'toHaveValue("Playwright test")' in spec_code
    assert 'getByText("Playwright test")' not in pom_path.read_text(encoding="utf-8")
