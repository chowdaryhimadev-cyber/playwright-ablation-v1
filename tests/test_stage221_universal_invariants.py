"""Unit tests for Stage 2.2.1 Universal Trace & Compiler Invariants (5 invariants)."""
from __future__ import annotations

import asyncio
import json

import pytest

from agents.explorer_v2.perception import LosslessPerception
from schemas.test_plan_ir import (
    AssertionCheckpoint,
    AssertionIR,
    AssertionKind,
    CheckpointCategory,
    LocatorChainIR,
    MatchMode,
    ProvenanceTag,
    SpecCallIR,
)
from utils.assertion_noise_filter import (
    filter_noisy_other_region_assertions,
    is_payload_rendered_outside_inputs,
    supersede_batch_state_checkpoints,
)
from utils.locator_resolver import strip_occluded_background_navigation_scope
from utils.trace_synthesis import compact_control_states_delta, compact_workflow_trace


# ---------------------------------------------------------------------------
# Invariant 1: Mount-default guard + batch state superseding
# ---------------------------------------------------------------------------


def test_supersede_batch_state_checkpoints_collapses_duplicate_control_assertions():
    loc_by_prop = {
        "sortSelect": LocatorChainIR(property_name="sortSelect", role="combobox", match_mode=MatchMode.EXACT, value="Sort order"),
        "sortSelect2": LocatorChainIR(property_name="sortSelect2", role="combobox", match_mode=MatchMode.EXACT, value="Sort order"),
        "urlCheck": LocatorChainIR(property_name="urlCheck", role="heading", match_mode=MatchMode.EXACT, value="Done"),
    }
    spec_flow = [
        SpecCallIR(step_type="pom_call", method_name="executeStep1"),
        SpecCallIR(
            step_type="assertion",
            assertion=AssertionIR(
                obligation_id="O1",
                provenance=ProvenanceTag.EXPLICIT_INTENT,
                description="Default mount value",
                kind=AssertionKind.TO_HAVE_VALUE,
                target_property="sortSelect",
                expected_value="default_asc",
            ),
        ),
        SpecCallIR(
            step_type="assertion",
            assertion=AssertionIR(
                obligation_id="O1",
                provenance=ProvenanceTag.EXPLICIT_INTENT,
                description="Final selected value",
                kind=AssertionKind.TO_HAVE_VALUE,
                target_property="sortSelect2",
                expected_value="price_low",
            ),
        ),
        SpecCallIR(step_type="pom_call", method_name="executeStep2"),
        SpecCallIR(
            step_type="assertion",
            assertion=AssertionIR(
                obligation_id="O2",
                provenance=ProvenanceTag.EXPLICIT_INTENT,
                description="Final heading",
                kind=AssertionKind.TO_BE_VISIBLE,
                target_property="urlCheck",
            ),
        ),
    ]
    collapsed = supersede_batch_state_checkpoints(spec_flow, loc_by_prop)
    val_asserts = [
        c.assertion
        for c in collapsed
        if c.step_type == "assertion" and c.assertion and c.assertion.kind == AssertionKind.TO_HAVE_VALUE
    ]
    assert len(val_asserts) == 1
    assert val_asserts[0].expected_value == "price_low"


# ---------------------------------------------------------------------------
# Invariant 2: Truthful rendered-text gate on ACTION_ECHO persistence readback
# ---------------------------------------------------------------------------


def test_is_payload_rendered_outside_inputs_rejects_input_only_and_absent_text():
    # Absent from both rendered text and non-input snapshot lines -> False
    assert is_payload_rendered_outside_inputs(
        "RegionAlpha",
        final_rendered_text="Order Confirmed! Reference #42",
        final_snapshot='- heading "Order Confirmed!"\n- textbox "Region": RegionAlpha\n',
    ) is False

    # Present in visible rendered text (innerText) -> True
    assert is_payload_rendered_outside_inputs(
        "Reference #42",
        final_rendered_text="Order Confirmed! Reference #42",
        final_snapshot='- heading "Order Confirmed!"\n',
    ) is True

    # Present in non-input snapshot text line -> True
    assert is_payload_rendered_outside_inputs(
        "Alice Mercer",
        final_rendered_text="",
        final_snapshot='- dialog "Receipt":\n  - text: Customer Alice Mercer\n',
    ) is True


# ---------------------------------------------------------------------------
# Invariant 3: Active-overlay background nav rejection + uniform >80-char prose filter
# ---------------------------------------------------------------------------


def test_strip_occluded_background_navigation_scope_when_overlay_active():
    target = {
        "role": "link",
        "name": "Guides",
        "landmark": {"role": "navigation", "name": "Sidebar"},
        "captured_locator": 'getByRole("navigation", { name: "Sidebar" }).getByRole("link", { name: "Guides" })',
        "captured_locator_verified": True,
    }
    strip_occluded_background_navigation_scope(target, active_overlay=True)
    assert "landmark" not in target
    assert "captured_locator" not in target
    assert target["captured_locator_verified"] is False


def test_uniform_prose_filter_rejects_long_workflow_outcome_prose():
    long_prose = "This is a very long documentation paragraph fragment exceeding eighty characters in length that should never be emitted."
    assert len(long_prose) > 80
    loc_by_prop = {
        "proseText": LocatorChainIR(property_name="proseText", match_mode=MatchMode.TEXT_SUBSTRING, value=long_prose),
        "pageUrl": LocatorChainIR(property_name="pageUrl", match_mode=MatchMode.TEXT_SUBSTRING, value="Guides"),
    }
    spec_flow = [
        SpecCallIR(
            step_type="assertion",
            assertion=AssertionIR(
                obligation_id="O1",
                provenance=ProvenanceTag.STATE_TRANSITION,
                description="Navigated to /guides",
                kind=AssertionKind.TO_HAVE_URL,
                expected_value="/guides",
            ),
        ),
        SpecCallIR(
            step_type="assertion",
            assertion=AssertionIR(
                obligation_id="O1",
                provenance=ProvenanceTag.EXPLICIT_INTENT,
                description="Long prose fragment",
                kind=AssertionKind.TO_CONTAIN_TEXT,
                target_property="proseText",
                expected_value=long_prose,
                region_scope="same_region",
                checkpoint=AssertionCheckpoint(
                    step_id="step_2",
                    requirement_id="O1",
                    expected_state=long_prose,
                    target_node_or_container="proseText",
                    assertion_type=AssertionKind.TO_CONTAIN_TEXT,
                    expected_value=long_prose,
                    category=CheckpointCategory.WORKFLOW_OUTCOME,
                    evidence="prose",
                ),
            ),
        ),
    ]
    kept = filter_noisy_other_region_assertions(spec_flow, loc_by_prop, workflow_goal="Open Guides")
    assert len(kept) == 1
    assert kept[0].assertion.kind == AssertionKind.TO_HAVE_URL


# ---------------------------------------------------------------------------
# Invariant 4: Reliable hittable duplicate index for generic/off-screen + honest observed_index fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_select_hittable_duplicate_index_handles_generic_role_and_offscreen_scroll():
    seen_codes: list[str] = []
    probe_result = json.dumps([
        {"index": 0, "visible": True, "pointer_hittable": True, "occluded": False},
        {"index": 1, "visible": True, "pointer_hittable": False, "occluded": True},
    ])

    class _GenericDupMCP:
        async def call_tool(self, tool_name: str, args: dict):
            code = str(args.get("code") or "")
            seen_codes.append(code)
            if "elementFromPoint" in code:
                return f"### Result\n{probe_result}\n"
            return "### Result\n12\n"

    perception = LosslessPerception(_GenericDupMCP(), "https://catalog.example.test/")
    idx = await perception.select_hittable_duplicate_index("", 12, role="generic", name="Buy Item")
    assert idx == 0
    assert any("getByText" in c and "scrollIntoView" in c and "elementFromPoint" in c for c in seen_codes)


def test_trace_synthesis_honors_recorded_observed_index_when_hittable_index_missing():
    snap = (
        "### Page\n- Page URL: https://catalog.example.test/\n```yaml\n"
        "- main:\n"
        '  - generic "Buy Now" [ref=e1]\n'
        '  - generic "Buy Now" [ref=e2]\n'
        "```"
    )
    obs = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click", "reason": "Click Buy Now"},
                "target": {"role": "generic", "name": "Buy Now", "ref": "e2", "observed_index": "0"},
                "before_snapshot": snap,
                "after_snapshot": snap + '\n- status: "Added"\n',
                "before_url": "https://catalog.example.test/",
                "after_url": "https://catalog.example.test/",
                "observed_at": "2026-12-21T10:00:00+00:00",
                "before_rendered": '{"text": "Catalog", "controls": []}',
                "after_rendered": '{"text": "Catalog Added", "controls": []}',
            }
        ],
    }
    compact = compact_workflow_trace(obs)
    assert compact["actions"][0]["target"]["observed_index"] == 0


# ---------------------------------------------------------------------------
# Invariant 5: Delta-only control-state compaction (200 unchanged checkboxes -> < 5 KB)
# ---------------------------------------------------------------------------


def test_compact_control_states_delta_shrinks_200_unchanged_checkboxes_under_5kb():
    before_cs = [
        {
            "key": f"filter_cb_{i}",
            "tag": "input",
            "input_type": "checkbox",
            "role": "checkbox",
            "accessible_name": f"Facet Option {i}",
            "dom_value": "on",
            "checked": False,
            "disabled": False,
            "visible": True,
        }
        for i in range(200)
    ]
    after_cs = [dict(c) for c in before_cs]
    # Flip 1 checkbox and add 1 targeted combobox
    after_cs[42]["checked"] = True
    after_cs.append({
        "key": "min_price",
        "tag": "select",
        "input_type": "select-one",
        "role": "combobox",
        "accessible_name": "",
        "dom_value": "500",
        "checked": None,
        "disabled": False,
        "visible": True,
    })

    raw_bytes = len(json.dumps(before_cs)) + len(json.dumps(after_cs))
    assert raw_bytes > 50_000

    kb, ka = compact_control_states_delta(
        before_cs,
        after_cs,
        target={"role": "combobox", "name": ""},
        action_kind="select",
    )
    compacted_bytes = len(json.dumps(kb)) + len(json.dumps(ka))
    assert compacted_bytes < 5_000
    assert any(c["key"] == "filter_cb_42" and c["checked"] is True for c in ka)
    assert any(c["key"] == "min_price" and c["dom_value"] == "500" for c in ka)

    # Also handles one-sided control_states (before only or after only) cleanly
    kb_only, ka_only = compact_control_states_delta(
        None,
        after_cs,
        target={"role": "combobox", "name": ""},
        action_kind="select",
    )
    assert kb_only == []
    assert len(json.dumps(ka_only)) < 5_000
    assert any(c["key"] == "min_price" for c in ka_only)
