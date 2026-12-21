"""Unit tests for Stage 2.2 Compiler Seams (combobox option preservation, pointer-hittability, noise/cross-route suppression)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.explorer_v2.perception import LosslessPerception
from schemas.test_plan_ir import AssertionIR, AssertionKind, LocatorChainIR, MatchMode, ProvenanceTag, SpecCallIR
from utils.assertion_noise_filter import (
    did_url_pathname_change,
    filter_noisy_other_region_assertions,
    is_volatile_or_noisy_assertion_text,
)
from utils.locator_resolver import (
    choose_preferred_duplicate_index,
    extract_sibling_combobox_options,
    extract_unique_combobox_option_anchor,
    resolve_unnamed_control_locator,
)
from utils.trace_synthesis import compact_workflow_trace


# ---------------------------------------------------------------------------
# Seam 1: Compact trace preserves sibling combobox <option> metadata after stripping before_snapshot
# ---------------------------------------------------------------------------


def test_compact_trace_preserves_sibling_combobox_options_for_has_text_resolution():
    before_snap = (
        "### Page\n"
        "- Page URL: https://shop.example.test/search?q=widgets\n"
        "```yaml\n"
        "- main:\n"
        "  - combobox [ref=cb1]:\n"
        '    - option "Low"\n'
        '    - option "100"\n'
        '    - option "500"\n'
        "  - combobox [ref=cb2]:\n"
        '    - option "500"\n'
        '    - option "1000"\n'
        '    - option "High"\n'
        "```"
    )
    after_snap = before_snap.replace('option "100"', 'option "100" [selected]')
    obs = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "select", "option_value": "100", "reason": "Select lower bound"},
                "target": {"role": "combobox", "name": "", "ref": "cb1"},
                "before_snapshot": before_snap,
                "after_snapshot": after_snap,
                "before_url": "https://shop.example.test/search?q=widgets",
                "after_url": "https://shop.example.test/search?q=widgets",
                "observed_at": "2026-12-21T10:00:00+00:00",
                "before_rendered": '{"text": "Search results", "controls": []}',
                "after_rendered": '{"text": "Search results filtered", "controls": []}',
            }
        ],
    }

    compact = compact_workflow_trace(obs)
    step0 = compact["actions"][0]
    assert "before_snapshot" not in step0
    sib_opts = step0["target"].get("sibling_combobox_options")
    assert isinstance(sib_opts, list) and len(sib_opts) == 2

    # Even with before_snapshot=None, locator_resolver resolves unique `has_text="Low"` via preserved metadata
    loc = resolve_unnamed_control_locator(
        step0["target"],
        "lowerBoundSelect",
        frames=[],
        before_snapshot=None,
    )
    assert loc is not None
    assert loc.role == "combobox"
    assert loc.has_text == "Low"

    # And sibling 2 resolves to "1000" (not shared "500")
    assert (
        extract_unique_combobox_option_anchor(
            None,
            target_ref="cb2",
            observed_index=1,
            sibling_combobox_options=extract_sibling_combobox_options(before_snap),
        )
        == "1000"
    )


# ---------------------------------------------------------------------------
# Seam 2: Duplicate-control pointer-hittability preference (no force: true)
# ---------------------------------------------------------------------------


def test_choose_preferred_duplicate_index_prefers_unobstructed_pointer_hittable_candidate():
    candidates = [
        {"index": 0, "visible": True, "pointer_hittable": False, "occluded": True},
        {"index": 1, "visible": False, "pointer_hittable": False, "occluded": True},
        {"index": 2, "visible": True, "pointer_hittable": True, "occluded": False},
    ]
    assert choose_preferred_duplicate_index(candidates, fallback_index=0) == 2


@pytest.mark.asyncio
async def test_capture_and_verify_locator_records_hittable_nth_index_without_force():
    probe_result = json.dumps([
        {"index": 0, "visible": True, "pointer_hittable": True, "occluded": False},
        {"index": 1, "visible": True, "pointer_hittable": False, "occluded": True},
    ])

    class _FakeMCP:
        async def call_tool(self, tool_name: str, args: dict):
            code = str(args.get("code") or "")
            if ".count()" in code:
                return "### Result\n2\n"
            if "elementFromPoint" in code:
                return f"### Result\n{probe_result}\n"
            return ""

    perception = LosslessPerception(_FakeMCP(), "https://catalog.example.test/")
    target = {
        "ref": "e9",
        "role": "button",
        "name": "Add Item",
        "playwright_locator": "getByRole('button', { name: 'Add Item', exact: true }).nth(1)",
        "observed_count": 2,
        "observed_index": 1,
    }
    await perception.capture_and_verify_locator(target)
    assert target["hittable_nth_index"] == 0
    assert target["observed_index"] == 0


# ---------------------------------------------------------------------------
# Seam 3: Relative timestamps, long prose fragments, stray punctuation, cross-route deleted payload
# ---------------------------------------------------------------------------


def test_volatile_or_noisy_assertion_text_filters_timestamps_prose_and_fragments():
    assert is_volatile_or_noisy_assertion_text("opened 12h ago") is True
    assert is_volatile_or_noisy_assertion_text("Updated 5 minutes ago by user") is True
    assert is_volatile_or_noisy_assertion_text("just now") is True
    assert is_volatile_or_noisy_assertion_text("Yesterday") is True
    assert is_volatile_or_noisy_assertion_text(") trailing broken fragment") is True
    assert is_volatile_or_noisy_assertion_text("A" * 85) is True

    # Clean domain assertions must NOT be filtered
    assert is_volatile_or_noisy_assertion_text("Order confirmed") is False
    assert is_volatile_or_noisy_assertion_text("Workspace Ready: Acme Cloud") is False


def test_did_url_pathname_change_suppresses_cross_route_deleted_payload():
    assert did_url_pathname_change("https://app.test/products", "https://app.test/view_cart") is True
    assert did_url_pathname_change("https://app.test/products?q=a", "https://app.test/products?q=b") is False
    assert did_url_pathname_change("https://app.test/tasks/", "https://app.test/tasks") is False


def test_filter_noisy_other_region_assertions_drops_volatile_timestamp_assertions():
    loc_by_prop = {
        "tsText": LocatorChainIR(property_name="tsText", match_mode=MatchMode.TEXT_SUBSTRING, value="updated 3h ago"),
        "okHeading": LocatorChainIR(property_name="okHeading", match_mode=MatchMode.TEXT_SUBSTRING, value="Order Confirmed"),
    }
    spec_flow = [
        SpecCallIR(
            step_type="assertion",
            assertion=AssertionIR(
                obligation_id="O1",
                provenance=ProvenanceTag.OBSERVED_OUTCOME,
                description="Volatile relative timestamp",
                kind=AssertionKind.TO_BE_VISIBLE,
                target_property="tsText",
                expected_value="updated 3h ago",
                region_scope="same_region",
            ),
        ),
        SpecCallIR(
            step_type="assertion",
            assertion=AssertionIR(
                obligation_id="O2",
                provenance=ProvenanceTag.OBSERVED_OUTCOME,
                description="Real confirmation",
                kind=AssertionKind.TO_BE_VISIBLE,
                target_property="okHeading",
                expected_value="Order Confirmed",
                region_scope="same_region",
            ),
        ),
    ]
    kept = filter_noisy_other_region_assertions(spec_flow, loc_by_prop, workflow_goal="Complete order")
    assert len(kept) == 1
    assert kept[0].assertion.expected_value == "Order Confirmed"
