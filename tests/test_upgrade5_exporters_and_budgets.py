import xml.etree.ElementTree as ET

from validators.report_exporters import (
    render_junit_xml,
    render_markdown_summary,
    render_sarif_json,
)
from validators.run_budget import RunBudgetTracker, evaluate_mutation_score_threshold


def _sample_report() -> dict:
    return {
        "verdict": "SURVIVED",
        "spec_path": "tests/checkout.spec.ts",
        "mutation_score": 0.5,
        "single_action_results": [
            {
                "mutation_id": "M1",
                "step_index": 1,
                "action_kind": "click",
                "target_property": "addCartBtn",
                "action_role": "business_mutation",
                "line_number": 12,
                "classification": "killed",
            },
            {
                "mutation_id": "M2",
                "step_index": 2,
                "action_kind": "fill",
                "target_property": "couponInput",
                "action_role": "business_mutation",
                "line_number": 13,
                "classification": "survived",
            },
            {
                "mutation_id": "M3",
                "step_index": 3,
                "action_kind": "click",
                "target_property": "submitBtn",
                "action_role": "business_mutation",
                "line_number": 14,
                "classification": "errored",
                "error": "Timeout after 45s",
            },
        ],
        "survived_mutations": [
            {
                "mutation_id": "M2",
                "step_index": 2,
                "action_kind": "fill",
                "target_property": "couponInput",
                "action_role": "business_mutation",
                "line_number": 13,
            }
        ],
        "quarantined_specs": [{"spec": "tests/checkout.spec.ts", "failure_category": "assertion_regression"}],
        "network_fatal_errors": [{"method": "POST", "url": "https://app.test/api/order", "status": 500, "reason": "same_origin_mutation_POST_500"}],
        "failure_triage": {"category": "locator_drift", "evidence_snippet": "strict mode violation"},
        "compaction_overflow": {"recommended_scope": "dialog"},
        "pr_diff_filter": {"selected_specs": ["tests/checkout.spec.ts"], "skipped_specs": ["tests/profile.spec.ts"]},
        "budget_status": {"exceeded": False, "elapsed_seconds": 12.4},
    }


def test_render_markdown_summary_includes_metrics_survived_flaky_and_overflow_scope():
    md = render_markdown_summary(_sample_report())
    assert "COMPACTION_OVERFLOW" in md
    assert "50.00%" in md
    assert "couponInput" in md
    assert "Flaky Specs | `1`" in md
    assert "Recommended re-capture scope: `dialog`" in md


def test_render_junit_xml_parses_cleanly_and_maps_killed_survived_errored():
    xml_str = render_junit_xml(_sample_report())
    root = ET.fromstring(xml_str)
    suite = root.find("testsuite")
    assert suite is not None
    assert suite.attrib["tests"] == "4"
    assert suite.attrib["failures"] == "1"
    assert suite.attrib["errors"] == "1"
    failures = root.findall(".//failure")
    errors = root.findall(".//error")
    assert len(failures) == 1 and failures[0].attrib["type"] == "SURVIVED_MUTATION"
    assert len(errors) == 1 and errors[0].attrib["type"] == "INFRA_ERROR"


def test_render_sarif_json_emits_valid_v210_schema_and_stable_rule_ids():
    sarif = render_sarif_json(_sample_report())
    assert sarif["version"] == "2.1.0"
    assert len(sarif["runs"]) == 1
    results = sarif["runs"][0]["results"]
    rule_ids = {r["ruleId"] for r in results}
    assert rule_ids == {
        "ABLATION-SURVIVED-MUTATION",
        "ABLATION-LOCATOR-DRIFT",
        "ABLATION-NETWORK-FATAL",
    }


def test_run_budget_tracker_and_min_mutation_score_threshold():
    now = {"t": 100.0}
    tracker = RunBudgetTracker(
        max_wall_seconds=10.0,
        max_llm_tokens=500,
        max_mutations=3,
        clock_fn=lambda: now["t"],
    )
    assert tracker.check_exceeded() is None

    tracker.record_tokens(500)
    assert tracker.check_exceeded() == "token_budget_exceeded"

    t_mut = RunBudgetTracker(max_mutations=2, clock_fn=lambda: now["t"])
    t_mut.record_mutation(2)
    assert t_mut.check_exceeded() is None
    assert t_mut.check_cap_reached() is True
    assert t_mut.should_stop_mutations() is True
    mut_status = t_mut.to_status()
    assert mut_status["CAP_REACHED"] is True
    assert mut_status["BUDGET_EXCEEDED"] is False
    assert mut_status["exceeded"] is False

    t_wall = RunBudgetTracker(max_wall_seconds=5.0, clock_fn=lambda: now["t"])
    now["t"] = 106.0
    assert t_wall.check_exceeded() == "wall_time_exceeded"

    assert evaluate_mutation_score_threshold(0.8, 0.75)["passed"] is True
    assert evaluate_mutation_score_threshold(0.5, 0.75)["passed"] is False
    assert evaluate_mutation_score_threshold(None, 0.75)["passed"] is False
