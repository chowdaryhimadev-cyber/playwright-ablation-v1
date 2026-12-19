import json
from pathlib import Path

from schemas.test_plan_ir import AssertionKind
from utils.ablation_hardener import DifferentialAblationOracle, classify_ablation_survivor
from utils.ir_compiler import compile_trace_to_test_plan_ir
from utils.pipeline_contracts import AblationGapClass, AblationHardeningContext, DifferentialWitness
from validators.action_ablation import _append_state_capture_hook, _read_ablated_observation


def test_differential_oracle_input_gap_when_normal_equals_ablated_despite_initial_noise():
    report = {"verdict": "SURVIVED", "neutralized_actions": ["await page.fill(...)"]}
    obs = {
        "url": "https://example.test/tasks",
        "aria_snapshot": '- heading "Tasks" [level=2]\n- row "TASK-1" [ref=r1]\n',
        "input_states": {"Filter": {"value": "", "checked": False, "role": "input"}},
    }
    ctx = classify_ablation_survivor(
        report,
        initial_snapshot='- heading "Loading..." [level=2]\n',
        final_snapshot=obs["aria_snapshot"],
        normal_observation=obs,
        attempt=1,
    )
    # Report has no ablated_observation yet, so add it:
    report["ablated_observation"] = dict(obs)
    ctx_diff = classify_ablation_survivor(
        report,
        initial_snapshot='- heading "Loading..." [level=2]\n',
        final_snapshot=obs["aria_snapshot"],
        normal_observation=obs,
        attempt=1,
    )
    assert ctx.gap_class == AblationGapClass.ASSERTION_GAP  # without ablated_obs, initial!=final
    assert ctx_diff.gap_class == AblationGapClass.INPUT_GAP
    assert ctx_diff.can_harden is False


def test_differential_oracle_extracts_ranked_witnesses():
    normal_obs = {
        "url": "https://example.test/tasks?q=pixel",
        "aria_snapshot": (
            '- heading "Filtered Results" [level=2]\n'
            '- row "TASK-8782 pixel bug" [ref=r1]\n'
        ),
        "input_states": {
            "Filter tasks": {"value": "pixel", "checked": False, "role": "textbox"},
        },
    }
    ablated_obs = {
        "url": "https://example.test/tasks",
        "aria_snapshot": (
            '- heading "All Tasks" [level=2]\n'
            '- row "TASK-8782 pixel bug" [ref=r1]\n'
            '- row "TASK-1000 other task" [ref=r2]\n'
        ),
        "input_states": {
            "Filter tasks": {"value": "", "checked": False, "role": "textbox"},
        },
    }
    oracle = DifferentialAblationOracle(normal_obs, ablated_obs)
    assert oracle.has_causal_delta() is True
    witnesses = oracle.extract_witnesses(limit=10)
    kinds = {w.kind for w in witnesses}
    assert "to_have_url" in kinds
    assert "to_have_value" in kinds
    assert "not_to_be_visible" in kinds
    assert "to_contain_text" in kinds


def test_ir_compiler_pins_one_char_filter_and_differential_witnesses():
    snap_before = '- textbox "Filter" [ref=f1]\n- row "TASK-9" [ref=r1]\n- row "TASK-1" [ref=r2]\n'
    snap_after = '- textbox "Filter" [ref=f1]\n- row "TASK-9" [ref=r1]\n'
    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_before, snap_after],
        "actions": [
            {
                "sequence": 1,
                "action": "type",
                "text": "9",
                "before_url": "https://example.test/tasks",
                "after_url": "https://example.test/tasks",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "target": {"role": "textbox", "name": "Filter"},
            }
        ],
    }
    witness = DifferentialWitness(
        kind="not_to_be_visible",
        target_role="row",
        target_name="TASK-1",
        expected_value="TASK-1",
    )
    ctx = AblationHardeningContext(
        gap_class=AblationGapClass.ASSERTION_GAP,
        differential_witnesses=(witness.to_dict(),),
    )
    ir = compile_trace_to_test_plan_ir(
        module_name="tasks",
        class_name="TasksPage",
        test_title="Filter tasks by 9",
        compact_trace=compact_trace,
        ablation_feedback=ctx,
    )
    assertions = [c.assertion for c in ir.spec_flow if c.assertion is not None]
    assert any(a.kind == AssertionKind.TO_HAVE_VALUE and a.expected_value == "9" for a in assertions)
    assert any(a.kind == AssertionKind.NOT_TO_BE_VISIBLE for a in assertions)


def test_ablation_state_capture_hook_and_reader(tmp_path: Path):
    out_file = tmp_path / "ablated_final_state.json"
    hooked = _append_state_capture_hook("import { test } from '@playwright/test';\ntest('x', async () => {});\n", out_file)
    assert "test.afterEach" in hooked
    assert "if (testInfo.status !== 'passed') return;" in hooked
    assert "ablated_final_state.json" in hooked

    payload = {"url": "https://example.test/", "aria_snapshot": '- heading "Hi"', "input_states": {}}
    out_file.write_text(json.dumps(payload), encoding="utf-8")
    assert _read_ablated_observation(out_file) == payload
