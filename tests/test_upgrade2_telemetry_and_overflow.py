import pytest

from agents.explorer_v2.dom_probe import (
    DRAIN_MUTATION_OBSERVER_JS,
    INSTALL_MUTATION_OBSERVER_JS,
    dedupe_and_prioritize_mutations,
)
from agents.explorer_v2.network_classifier import (
    classify_network_response,
    summarize_network_events,
)
from utils.trace_synthesis import CompactionOverflowError, compact_workflow_trace


def _base_action(
    *,
    seq: int = 1,
    transient_mutations: list[dict] | None = None,
    network_warnings: list[dict] | None = None,
    same_origin_mutations: list[dict] | None = None,
    before_control_states: list[dict] | None = None,
    after_control_states: list[dict] | None = None,
) -> dict:
    snap = '- button "Save" [ref=e1]'
    return {
        "sequence": seq,
        "action": {
            "action": "click",
            "observation_mode": "interactive",
            "evaluation_previous_goal": "unknown",
            "memory": "",
            "goal_achieved": True,
            "target_id": 0,
            "text": "",
            "intent_quote": "Click Save",
            "reason": "Save record",
            "outcome_ids": ["O1"],
        },
        "target": {"tag": "button", "role": "button", "name": "Save", "ref": "e1"},
        "before_snapshot": snap,
        "after_snapshot": snap,
        "before_url": "https://app.example.test/leads",
        "after_url": "https://app.example.test/leads",
        "observed_at": "2026-12-18T00:00:00Z",
        "before_rendered": '{"text": "Leads", "controls": []}',
        "after_rendered": '{"text": "Leads", "controls": []}',
        "dialog_events": [],
        "before_input_values": {},
        "after_input_values": {},
        "before_control_states": before_control_states or [],
        "after_control_states": after_control_states or [],
        "observed_wait_ms": 0,
        "transient_mutations": transient_mutations or [],
        "network_fatal_errors": [],
        "network_warnings": network_warnings or [],
        "same_origin_mutations": same_origin_mutations or [],
    }


def test_mutation_observer_scripts_and_dedupe_prioritizes_live_regions():
    assert "MAX_BUFFER = 200" in INSTALL_MUTATION_OBSERVER_JS
    assert "__haviMutationBuffer" in DRAIN_MUTATION_OBSERVER_JS

    raw = [
        {"kind": "text_change", "role": "", "text": "Loading...", "is_live_region": False},
        {"kind": "text_change", "role": "", "text": "Loading...", "is_live_region": False},
        {"kind": "added", "role": "alert", "text": "Email already taken", "is_live_region": True},
        {"kind": "added", "role": "alert", "text": "Email already taken", "is_live_region": True},
    ]
    out = dedupe_and_prioritize_mutations(raw)
    assert len(out) == 2
    assert out[0]["is_live_region"] is True
    assert out[0]["role"] == "alert"
    assert out[0]["seen_count"] == 2
    assert out[1]["is_live_region"] is False
    assert out[1]["seen_count"] == 2


def test_origin_classified_network_filtering():
    page = "https://app.example.test/dashboard"

    tp_js = classify_network_response(page, "https://cdn.analytics.example/pixel.js", "GET", 404, "script")
    assert tp_js["origin_class"] == "third_party"
    assert tp_js["severity"] == "warning"

    tp_font = classify_network_response(page, "https://fonts.gstatic.com/foo.woff2", "GET", 404, "font")
    assert tp_font["origin_class"] == "third_party"
    assert tp_font["severity"] == "warning"

    fav = classify_network_response(page, "https://app.example.test/favicon.ico", "GET", 404, "image")
    assert fav["origin_class"] == "same_origin"
    assert fav["severity"] == "warning"

    post_500 = classify_network_response(page, "https://app.example.test/api/leads", "POST", 500, "fetch")
    assert post_500["severity"] == "fatal"

    post_400 = classify_network_response(page, "https://app.example.test/api/leads", "POST", 400, "xhr")
    assert post_400["severity"] == "fatal"

    get_503 = classify_network_response(page, "https://app.example.test/api/leads", "GET", 503, "fetch")
    assert get_503["severity"] == "fatal"

    fatal, warnings, muts = summarize_network_events(
        page,
        [
            {"url": "https://cdn.analytics.example/pixel.js", "method": "GET", "status": 404, "resource_type": "script"},
            {"url": "https://app.example.test/api/leads", "method": "POST", "status": 201, "resource_type": "fetch", "entity_id": "lead_9"},
            {"url": "https://app.example.test/api/leads", "method": "POST", "status": 500, "resource_type": "fetch"},
        ],
    )
    assert len(fatal) == 1
    assert len(warnings) == 1
    assert len(muts) == 2
    assert muts[0] == {"method": "POST", "path": "/api/leads", "status": 201, "entity_id": "lead_9"}


def test_compaction_preserves_live_regions_and_mutations_while_pruning_warnings_and_unchanged_controls():
    unchanged_controls = [
        {"key": f"k{i}", "tag": "button", "role": "button", "accessible_name": f"Btn {i}", "disabled": False}
        for i in range(12)
    ]
    changed_control = {"key": "k_save", "tag": "button", "role": "button", "accessible_name": "Save", "disabled": False}
    changed_after = {"key": "k_save", "tag": "button", "role": "button", "accessible_name": "Save", "disabled": True}

    warnings = [
        {"url": f"https://cdn.example/{i}.js", "origin_class": "third_party", "method": "GET", "status": 404, "severity": "warning"}
        for i in range(15)
    ]
    obs = {
        "status": "observed",
        "actions": [
            _base_action(
                transient_mutations=[
                    {"kind": "added", "role": "alert", "text": "Saved!", "is_live_region": True, "seen_count": 1},
                    {"kind": "text_change", "role": "", "text": "spinner", "is_live_region": False, "seen_count": 1},
                ],
                network_warnings=warnings,
                same_origin_mutations=[{"method": "POST", "path": "/api/leads", "status": 201}],
                before_control_states=unchanged_controls + [changed_control],
                after_control_states=unchanged_controls + [changed_after],
            )
        ],
    }

    # Tight budget forces Stage 4/5 pruning without overflowing invariants
    compacted = compact_workflow_trace(obs, max_characters=1900)
    act0 = compacted["actions"][0]
    assert "network_warnings" not in act0
    assert any(m.get("is_live_region") and m.get("text") == "Saved!" for m in act0["transient_mutations"])
    assert act0["same_origin_mutations"] == [{"method": "POST", "path": "/api/leads", "status": 201}]
    assert len(act0["after_control_states"]) == 1
    assert act0["after_control_states"][0]["key"] == "k_save"


def test_compaction_overflow_error_is_typed_value_error_with_scope_and_breakdown():
    obs_dialog = {
        "status": "observed",
        "actions": [
            _base_action(
                transient_mutations=[
                    {"kind": "added", "role": "dialog", "text": "Confirm " + ("x" * 180), "is_live_region": True}
                ]
            )
        ],
    }
    with pytest.raises(CompactionOverflowError) as exc_info:
        compact_workflow_trace(obs_dialog, max_characters=120)

    err = exc_info.value
    assert isinstance(err, ValueError)
    assert str(err).startswith("COMPACTION_OVERFLOW:")
    assert err.recommended_scope == "dialog"
    assert err.current_chars > err.max_characters
    assert set(err.protected_breakdown.keys()) == {"controls", "live_regions", "mutations", "network", "other"}

    obs_main = {
        "status": "observed",
        "actions": [
            _base_action(
                before_control_states=[{"key": "c1", "tag": "input", "role": "checkbox", "accessible_name": "Agree", "checked": False}],
                after_control_states=[{"key": "c1", "tag": "input", "role": "checkbox", "accessible_name": "Agree", "checked": True}],
            )
        ],
    }
    with pytest.raises(CompactionOverflowError) as main_exc:
        compact_workflow_trace(obs_main, max_characters=120)
    assert main_exc.value.recommended_scope == "main"
