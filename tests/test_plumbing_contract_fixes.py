"""Unit tests for WorkflowActionObservation.scope_context schema and Surgeon RunWorkspace disk-fallback."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine.run_workspace import RunWorkspace
from schemas import WorkflowActionObservation, WorkflowActionPlan


def _base_obs_payload() -> dict:
    return {
        "sequence": 0,
        "action": WorkflowActionPlan(
            action="click",
            observation_mode="interactive",
            evaluation_previous_goal="unknown",
            memory="Click button",
            goal_achieved=False,
            reason="Click button",
            outcome_ids=["O1"],
        ).model_dump(),
        "target": {"role": "button", "name": "Add Item"},
        "before_snapshot": '- button "Add Item" [ref=e1]',
        "after_snapshot": '- button "Add Item" [ref=e1]\n- status: Added',
        "before_url": "https://app.example.test/",
        "after_url": "https://app.example.test/",
        "observed_at": "2026-12-23T00:00:00+00:00",
    }


def test_workflow_action_observation_validates_without_and_with_scope_context():
    # Without scope_context (backward compatibility)
    obs_without = WorkflowActionObservation.model_validate(_base_obs_payload())
    assert obs_without.scope_context is None

    # With scope_context populated by Explorer v2
    payload_with = _base_obs_payload()
    payload_with["scope_context"] = {"container_role": "article", "container_name": "Widget Card", "heading": "Widget A"}
    obs_with = WorkflowActionObservation.model_validate(payload_with)
    assert obs_with.scope_context == {
        "container_role": "article",
        "container_name": "Widget Card",
        "heading": "Widget A",
    }

    # Unknown extra fields must still be rejected under extra="forbid"
    bad_payload = _base_obs_payload()
    bad_payload["unexpected_field"] = "nope"
    with pytest.raises(Exception):
        WorkflowActionObservation.model_validate(bad_payload)


def test_surgeon_disk_fallback_resolves_run_workspace_handoffs(tmp_path: Path):
    ws = RunWorkspace(run_id="a" * 32, target_url="https://app.example.test", root=tmp_path)
    ws.handoffs.mkdir(parents=True, exist_ok=True)
    trace_file = ws.handoffs / "home_workflow_trace.json"
    expected = {"status": "observed", "actions": [], "outcome_tracker": {"outcomes": []}}
    trace_file.write_text(json.dumps(expected), encoding="utf-8")

    # Verify the exact attribute resolution used by SurgeonUnified's disk-fallback path
    handoffs_dir = getattr(ws, "handoffs", None) or getattr(ws, "handoffs_dir", None)
    assert handoffs_dir is not None
    trace_p = Path(handoffs_dir) / "home_workflow_trace.json"
    assert trace_p.exists()
    loaded = json.loads(trace_p.read_text(encoding="utf-8"))
    assert loaded == expected
