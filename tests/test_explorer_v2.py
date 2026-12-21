"""Offline unit tests for modular FlowExplorerV2 (perception, tool_guards, ledger, runner)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agents.explorer_v2.ledger import ExplorerV2Decision, ProgressLedger
from agents.explorer_v2.perception import LosslessPerception
from agents.explorer_v2.runner import FlowExplorerV2Runner
from agents.explorer_v2.tool_guards import ToolGuards
from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files
from utils.outcome_tracker import OutcomeTracker
from utils.trace_synthesis import compact_workflow_trace


class _FakeMCP:
    def __init__(self, snapshots: list[str]) -> None:
        self.snapshots = list(snapshots)
        self.idx = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, args))
        if name == "browser_evaluate":
            fn = args.get("function", "")
            if "innerText" in fn:
                return '### Result\n{"url": "https://example.com/", "text": "Search Results"}\n'
            return "### Result\ntrue\n"
        if name == "browser_snapshot":
            snap = self.snapshots[min(self.idx, len(self.snapshots) - 1)]
            return snap
        if name == "browser_generate_locator":
            return "### Result\ngetByRole('button', { name: 'Submit' })\n"
        if name in ("browser_click", "browser_type", "browser_select_option", "browser_navigate_back", "browser_navigate"):
            if name != "browser_navigate" or self.idx > 0:
                self.idx += 1
            return "ok"
        return ""


def test_perception_surfaces_disabled_and_hrefless_links_without_burning_budget():
    snap = """Page URL: https://example.com/shop
- main:
  - button "Disabled Save" [disabled] [ref=e1]
  - link "Quick Action" [ref=e2]
  - link "Hash Action" [ref=e3]:
    - /url: "#"
  - button "Continue" [ref=e4]
"""
    mcp = _FakeMCP([snap])
    perception = LosslessPerception(mcp, "https://example.com/shop")
    state = asyncio.run(perception.observe("https://example.com/shop"))

    by_name = {c["name"]: c for c in state.controls}
    assert by_name["Disabled Save"]["disabled"] is True
    assert by_name["Quick Action"]["role"] == "link"
    assert by_name["Quick Action"]["url"] == ""
    assert by_name["Hash Action"]["role"] == "link"
    assert by_name["Hash Action"]["url"] == "#"
    assert by_name["Continue"]["disabled"] is False


def test_tool_guards_blocks_disabled_cross_origin_and_repeat_cycles():
    guards = ToolGuards("https://example.com")

    # Disabled target guard
    d1 = guards.check("click", {"role": "button", "name": "Save", "disabled": True}, "https://example.com")
    assert not d1.allowed and d1.code == "DISABLED_TARGET"

    # Cross-origin link guard
    d2 = guards.check("click", {"role": "link", "name": "External", "url": "https://other.org/home"}, "https://example.com")
    assert not d2.allowed and d2.code == "CROSS_ORIGIN_BLOCKED"

    # Href-less / '#' same-page JS action links are allowed
    d3 = guards.before_tool_call("click", {"role": "link", "name": "Open Tab", "url": "#"}, "https://example.com")
    assert d3.allowed and d3.code == "OK"

    # Reload is allowed without requiring English prompt keywords
    d_reload = guards.before_tool_call("reload", None, "https://example.com/page")
    assert d_reload.allowed and d_reload.code == "OK"

    # Normalized repeat cycle across changing volatile URL hashes (#step1 vs #step2)
    tgt = {"role": "button", "name": "Next"}
    r1 = guards.check("click", tgt, "https://example.com/page#a")
    r2 = guards.check("click", tgt, "https://example.com/page#b")
    r3 = guards.check("click", tgt, "https://example.com/page#c")
    assert r1.allowed and r1.code == "OK"
    assert not r2.allowed and r2.code == "REPEAT_CYCLE_WARNING"
    assert not r3.allowed and r3.code == "REPEAT_CYCLE_BLOCKED"


def test_ledger_type_select_no_false_stall_and_fail_closed_gap_status():
    ledger = ProgressLedger()
    type_dec = ExplorerV2Decision(
        evaluation_previous_goal="unknown",
        memory="Typing password",
        is_request_satisfied=False,
        is_progress_being_made=True,
        is_in_loop=False,
        action="type",
        target_id=0,
        text="secret",
        reason="Enter password",
    )
    # Fresh type with empty AX delta must NOT increment n_stalls
    assert ledger.record_step_outcome(type_dec, "type", state_delta_non_empty=False) is None
    assert ledger.n_stalls == 0

    # Empty delta on click increments n_stalls: 1 -> steering, 2 -> steering, 3 -> TERMINATE_GAP
    click_dec = ExplorerV2Decision(
        evaluation_previous_goal="failed",
        memory="Clicked dead button",
        is_request_satisfied=False,
        is_progress_being_made=False,
        is_in_loop=False,
        action="click",
        target_id=1,
        reason="Click button",
    )
    steer1 = ledger.record_step_outcome(click_dec, "click", state_delta_non_empty=False)
    assert steer1 is not None and steer1 != "TERMINATE_GAP"
    assert ledger.n_stalls == 1

    steer2 = ledger.record_step_outcome(click_dec, "click", state_delta_non_empty=False)
    assert steer2 is not None and steer2 != "TERMINATE_GAP"
    assert ledger.n_stalls == 2

    term = ledger.record_step_outcome(click_dec, "click", state_delta_non_empty=False)
    assert term == "TERMINATE_GAP"
    assert ledger.n_stalls == 3

    tracker = OutcomeTracker(["Click button and verify result."])
    status, gap = ledger.finalize_observation_status(tracker, [{"sequence": 0}])
    assert status == "gap" and gap

    # finish(goal_achieved=False) and timeout / max_steps always force 'gap'
    for t_status, achieved in [("completed", False), ("timeout", False), ("max_steps", False)]:
        l2 = ProgressLedger()
        l2.mark_terminal(t_status, goal_achieved=achieved, reason="Did not finish", is_request_satisfied=False)
        st, gp = l2.finalize_observation_status(tracker, [{"sequence": 0}])
        assert st == "gap" and gp


def test_runner_end_to_end_compiles_via_compact_trace_and_ir_compiler(tmp_path: Path):
    snap0 = """Page URL: https://example.com/
- main:
  - textbox "Search" [ref=e1]
  - button "Submit" [ref=e2]
"""
    snap1 = """Page URL: https://example.com/
- main:
  - textbox "Search" [ref=e1]: "alpha"
  - button "Submit" [ref=e2]
"""
    snap2 = """Page URL: https://example.com/results
- main:
  - heading "Search Results" [ref=e3]
"""
    mcp = _FakeMCP([snap0, snap1, snap2])
    decisions = iter([
        {
            "evaluation_previous_goal": "unknown",
            "memory": "Step 1: type search term",
            "is_request_satisfied": False,
            "is_progress_being_made": True,
            "is_in_loop": False,
            "action": "type",
            "target_id": 0,
            "text": "alpha",
            "reason": "Type search query",
        },
        {
            "evaluation_previous_goal": "success",
            "memory": "Step 2: click Submit",
            "is_request_satisfied": False,
            "is_progress_being_made": True,
            "is_in_loop": False,
            "action": "click",
            "target_id": 1,
            "reason": "Submit search",
        },
        {
            "evaluation_previous_goal": "success",
            "memory": "Observed Search Results heading",
            "goal_achieved": True,
            "is_request_satisfied": True,
            "is_progress_being_made": True,
            "is_in_loop": False,
            "action": "finish",
            "success": True,
            "reason": "Goal achieved",
        },
    ])

    async def _fake_decision(_prompt: str, _schema: dict) -> dict:
        return next(decisions)

    runner = FlowExplorerV2Runner(mcp, "https://example.com/", decision_fn=_fake_decision)
    obs = asyncio.run(
        runner.run(
            "https://example.com/",
            "Search for 'alpha', click Submit, and verify Search Results heading is visible.",
            max_actions=10,
            timeout_s=30.0,
        )
    )
    assert obs["status"] == "observed"
    assert len(obs["actions"]) == 2
    for key in (
        "status", "gap", "planner_reason", "actions", "snapshots", "outcome_tracker",
        "initial_rendered", "initial_snapshot", "required_numeric_inputs",
        "filter_obligations", "decision_requests", "last_decision", "decision_states", "metadata_refreshes",
    ):
        assert key in obs

    compact = compact_workflow_trace(obs)
    assert compact["status"] == "observed"
    assert len(compact["actions"]) == 2

    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/",
        class_name="ExampleHomePage",
        test_title="FR-V2-E2E: Search for 'alpha', click Submit, and verify Search Results heading is visible.",
        compact_trace=compact,
        workflow_outcomes=obs["outcome_tracker"]["outcomes"],
        base_url="https://example.com/",
    )
    pom_path = tmp_path / "pages" / "ExampleHomePage.ts"
    spec_path = tmp_path / "tests" / "example.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert "expect(" in spec_code


def test_last_action_delta_and_repeat_cycle_warning_steers_to_observed():
    snap0 = """Page URL: https://example.com/item
- main:
  - button "Confirm" [ref=e1]
  - status "Badge" [ref=e2]: "0"
"""
    snap1 = """Page URL: https://example.com/item
- main:
  - button "Confirm" [ref=e1]
  - status "Badge" [ref=e2]: "1"
"""
    mcp = _FakeMCP([snap0, snap1])
    prompts: list[str] = []
    decisions = iter([
        {
            "evaluation_previous_goal": "unknown",
            "memory": "Click Confirm",
            "is_request_satisfied": False,
            "is_progress_being_made": True,
            "is_in_loop": False,
            "action": "click",
            "target_id": 0,
            "reason": "Click Confirm",
        },
        # Repeat attempt -> triggers REPEAT_CYCLE_WARNING (n_stalls=1), steers back!
        {
            "evaluation_previous_goal": "unknown",
            "memory": "Try Confirm again",
            "is_request_satisfied": False,
            "is_progress_being_made": True,
            "is_in_loop": False,
            "action": "click",
            "target_id": 0,
            "reason": "Retry Confirm",
        },
        # LLM inspects last_action_delta & sees Badge "1", finishes cleanly!
        {
            "evaluation_previous_goal": "success",
            "memory": "Badge updated to 1",
            "goal_achieved": True,
            "is_request_satisfied": True,
            "is_progress_being_made": True,
            "is_in_loop": False,
            "action": "stop",
            "success": True,
            "reason": "Badge already updated to 1",
        },
    ])

    async def _fake_dec(prompt: str, _schema: dict) -> dict:
        prompts.append(prompt)
        return next(decisions)

    runner = FlowExplorerV2Runner(mcp, "https://example.com/item", decision_fn=_fake_dec)
    obs = asyncio.run(runner.run("https://example.com/item", "Click Confirm and verify Badge updates to 1."))
    assert obs["status"] == "observed"
    assert len(obs["actions"]) == 1
    assert '"last_action_delta": "New/updated state:' in prompts[1]
    assert "Feedback: This action with the same target and value was already executed" in prompts[2]


def test_recoverable_mcp_tool_error_steers_press_key_escape_and_consecutive_error_gaps():
    class _InterceptingMCP(_FakeMCP):
        def __init__(self, snapshots: list[str], fail_clicks: int) -> None:
            super().__init__(snapshots)
            self.fail_clicks = fail_clicks

        async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
            if name == "browser_click" and self.fail_clicks > 0:
                self.fail_clicks -= 1
                raise RuntimeError("TimeoutError: locator.click: Timeout 5000ms exceeded.\niframe intercepts pointer events")
            return await super().call_tool(name, args)

    snap0 = """Page URL: https://example.com/
- main:
  - button "Open" [ref=e1]
"""
    snap1 = """Page URL: https://example.com/next
- main:
  - heading "Next Page" [ref=e2]
"""
    # Case A: 1st click fails -> press_key("Escape") recovers -> click succeeds (snap0 -> snap1) -> finish observed
    mcp_ok = _InterceptingMCP([snap0, snap1], fail_clicks=1)
    prompts: list[str] = []
    decs_ok = iter([
        {"action": "click", "target_id": 0, "reason": "Click Open"},
        {"action": "press_key", "key": "Escape", "reason": "Dismiss blocking overlay"},
        {"action": "click", "target_id": 0, "reason": "Retry Open after Escape"},
        {
            "action": "stop",
            "goal_achieved": True,
            "is_request_satisfied": True,
            "success": True,
            "reason": "Reached Next Page",
        },
    ])

    async def _dec_ok(prompt: str, _schema: dict) -> dict:
        prompts.append(prompt)
        return next(decs_ok)

    obs_ok = asyncio.run(
        FlowExplorerV2Runner(mcp_ok, "https://example.com/", decision_fn=_dec_ok).run(
            "https://example.com/", "Click Open and verify Next Page is visible."
        )
    )
    assert obs_ok["status"] == "observed"
    assert any("TOOL_ERROR:" in p for p in prompts)
    assert any(c[0] == "browser_press_key" and c[1].get("key") == "Escape" for c in mcp_ok.calls)

    # Case B: 3 consecutive MCP errors (default max_stalls=3) -> fail closed to gap
    mcp_fail = _InterceptingMCP([snap0, snap0, snap0, snap0], fail_clicks=3)
    decs_fail = iter([
        {"action": "click", "target_id": 0, "reason": "Click Open"},
        {"action": "click", "target_id": 0, "reason": "Retry Open"},
        {"action": "click", "target_id": 0, "reason": "Retry Open 3"},
    ])

    async def _dec_fail(_prompt: str, _schema: dict) -> dict:
        return next(decs_fail)

    obs_fail = asyncio.run(
        FlowExplorerV2Runner(mcp_fail, "https://example.com/", decision_fn=_dec_fail).run(
            "https://example.com/", "Click Open and verify Next Page is visible."
        )
    )
    assert obs_fail["status"] == "gap"
    assert "intercepts pointer events" in obs_fail["gap"]


def test_mcp_bridge_ad_host_blocking_default_and_opt_out(monkeypatch):
    from agents.mcp_bridge import build_mcp_ad_block_args

    monkeypatch.delenv("QA_BLOCK_AD_HOSTS", raising=False)
    args_on = build_mcp_ad_block_args()
    assert args_on[0] == "--blocked-origins"
    assert "googlesyndication.com" in args_on[1]
    assert "doubleclick.net" in args_on[1]

    monkeypatch.setenv("QA_BLOCK_AD_HOSTS", "0")
    assert build_mcp_ad_block_args() == []


def test_perception_preserves_dialog_and_iframe_controls():
    snap = """Page URL: https://example.com/page
- main:
  - dialog "Notice":
    - button "Close" [ref=e10]
  - iframe [ref=e11]:
    - button "Dismiss" [ref=f1e2]
    - link "Continue" [ref=f1e3]:
      - /url: "/next"
"""
    perception = LosslessPerception(_FakeMCP([snap]), "https://example.com/page")
    controls = perception.parse_controls(snap, "https://example.com/page")
    by_ref = {c["ref"]: c for c in controls}
    assert by_ref["e10"]["name"] == "Close"
    assert by_ref["f1e2"]["name"] == "Dismiss"
    assert by_ref["f1e3"]["name"] == "Continue"
    assert by_ref["f1e3"]["url"] == "https://example.com/next"


def test_perception_cold_boot_hydration_wait_and_fast_path(monkeypatch):
    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    empty_snap = "Page URL: https://example.com/app\n- generic: Loading...\n"
    ready_snap = """Page URL: https://example.com/app
- main:
  - button "Launch" [ref=e1]
"""

    class _HydratingMCP(_FakeMCP):
        def __init__(self) -> None:
            super().__init__([empty_snap, empty_snap, ready_snap])
            self.snap_calls = 0

        async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
            self.calls.append((name, args))
            if name == "browser_snapshot":
                snap = self.snapshots[min(self.snap_calls, len(self.snapshots) - 1)]
                self.snap_calls += 1
                return snap
            return "### Result\ntrue\n"

    # Cold-boot path: polls until controls appear
    mcp_cold = _HydratingMCP()
    p_cold = LosslessPerception(mcp_cold, "https://example.com/app")
    st_cold = asyncio.run(p_cold.observe("https://example.com/app", max_hydration_wait_s=5.0))
    assert mcp_cold.snap_calls == 3
    assert len(st_cold.controls) == 1
    assert st_cold.controls[0]["name"] == "Launch"

    # Fast path: returns on 1st snapshot when controls > 0
    mcp_fast = _FakeMCP([ready_snap])
    p_fast = LosslessPerception(mcp_fast, "https://example.com/app")
    st_fast = asyncio.run(p_fast.observe("https://example.com/app", max_hydration_wait_s=5.0))
    snap_count = sum(1 for n, _ in mcp_fast.calls if n == "browser_snapshot")
    assert snap_count == 1
    assert len(st_fast.controls) == 1


def test_wait_recovery_action_clamped_and_consecutive_empty_waits_gap(monkeypatch):
    async def _fast_sleep(_sec):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    empty_snap = "Page URL: https://example.com/empty\n- generic: Loading...\n"
    mcp = _FakeMCP([empty_snap])
    decs = iter([
        {"action": "wait", "wait_seconds": 99.0, "reason": "Wait for hydration"},
        {"action": "wait", "wait_seconds": 0.1, "reason": "Wait again"},
    ])

    async def _fake_dec(_prompt: str, _schema: dict) -> dict:
        return next(decs)

    obs = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/empty", decision_fn=_fake_dec).run(
            "https://example.com/empty", "Click Launch and verify Ready."
        )
    )
    assert obs["status"] == "gap"
    wait_calls = [args for name, args in mcp.calls if name == "browser_wait_for"]
    assert len(wait_calls) == 2
    assert wait_calls[0]["time"] == 5.0  # clamped to max 5.0s
    assert wait_calls[1]["time"] == 1.0  # clamped to min 1.0s
    assert obs["actions"] == []  # wait logged in decision_states, never polluting IR actions


def test_perception_extracts_clickable_generic_cursor_pointer_and_skips_wrappers():
    snap = """Page URL: https://example.com/catalog
- main:
  - generic [ref=e1] [cursor=pointer]:
    - generic [ref=e2]: \uf07a
    - text: Add item
  - generic "Quick Buy" [ref=e3] [cursor=pointer]
  - generic [ref=e4] [cursor=pointer]:
    - button "Save" [ref=e5]
  - generic [ref=e6] [cursor=pointer]: "This is a very long multi-sentence container description that exceeds eighty characters and should be skipped as noise"
  - generic [ref=e7] [cursor=pointer]
"""
    perception = LosslessPerception(_FakeMCP([snap]), "https://example.com/catalog")
    controls = perception.parse_controls(snap, "https://example.com/catalog")
    by_ref = {c["ref"]: c for c in controls}
    assert by_ref["e1"]["role"] == "generic"
    assert by_ref["e1"]["name"] == "Add item"
    assert by_ref["e3"]["role"] == "generic"
    assert by_ref["e3"]["name"] == "Quick Buy"
    assert "e5" in by_ref and by_ref["e5"]["role"] == "button"
    assert "e4" not in by_ref  # wrapper around button "Save" skipped
    assert "e6" not in by_ref  # >80 char wrapper skipped
    assert "e7" not in by_ref  # unnamed generic skipped


def test_ir_compiler_rejects_stopword_text_and_captures_url_query_param(tmp_path: Path):
    from utils.ir_compiler import _is_valid_text_assertion_candidate

    assert not _is_valid_text_assertion_candidate("The")
    assert not _is_valid_text_assertion_candidate("of")
    assert not _is_valid_text_assertion_candidate("In")
    assert not _is_valid_text_assertion_candidate("--")
    assert _is_valid_text_assertion_candidate("Filtered Results")

    trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "target": {"role": "combobox", "name": "Filter items", "playwright_locator": "getByRole('combobox', { name: 'Filter items' })"},
                "value": "alpha",
                "before_url": "https://example.com/items",
                "after_url": "https://example.com/items?q=alpha",
                "before_snapshot": "- main:\n  - combobox \"Filter items\" [ref=e1]\n  - text: The\n",
                "after_snapshot": "- main:\n  - combobox \"Filter items\" [ref=e1]: \"alpha\"\n  - text: The\n  - heading \"Filtered Items\" [ref=e2]\n",
                "semantic_delta": {"added": [{"role": "heading", "name": "Filtered Items"}]},
                "rendered_text_delta": {"added": ["The", "Filtered Items"]},
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/items",
        class_name="ItemsPage",
        test_title="FR-TEST: Search for 'alpha' in the filter and verify the list updates.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Search for 'alpha' in the filter and verify the list updates.", "assertion_required": True}],
        base_url="https://example.com/items",
    )
    pom_path = tmp_path / "pages" / "ItemsPage.ts"
    spec_path = tmp_path / "tests" / "items.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert 'getByText("The"' not in spec_code
    assert "?q=alpha" in spec_code or "q\\=alpha" in spec_code



def test_trace_synthesis_binds_frame_scoped_refs_and_rejects_unbound():
    import pytest
    from utils.trace_synthesis import compact_workflow_trace

    snapshot = (
        "- textbox \"Search catalog\" [ref=f1e40]\n"
        "- generic [ref=f2e106] [cursor=pointer]:\n"
        "  - generic [ref=f2e107]: \uf07a\n"
        "  - text: Add item\n"
    )
    observations = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": {
                    "action": "type",
                    "target_id": 1,
                    "text": "widget",
                    "text_source": "observed",
                    "submit": True,
                    "reason": "Search catalog.",
                },
                "target": {
                    "id": "1",
                    "ref": "f1e40",
                    "role": "textbox",
                    "name": "Search catalog",
                    "playwright_locator": "getByRole('textbox', { name: 'Search catalog' })",
                },
                "before_url": "https://example.com/catalog",
                "after_url": "https://example.com/catalog",
                "before_snapshot": snapshot,
                "after_snapshot": snapshot,
                "before_rendered": "",
                "after_rendered": "",
                "observed_at": "2026-12-04T00:00:00Z",
            },
            {
                "sequence": 1,
                "action": {
                    "action": "click",
                    "target_id": 2,
                    "text": "",
                    "text_source": "observed",
                    "submit": False,
                    "reason": "Add item.",
                },
                "target": {
                    "id": "2",
                    "ref": "f2e106",
                    "role": "generic",
                    "name": "Add item",
                    "playwright_locator": "getByText('Add item').first()",
                },
                "before_url": "https://example.com/catalog",
                "after_url": "https://example.com/catalog",
                "before_snapshot": snapshot,
                "after_snapshot": snapshot,
                "before_rendered": "",
                "after_rendered": "",
                "observed_at": "2026-12-04T00:00:00Z",
            },
        ],
    }

    trace = compact_workflow_trace(observations)
    assert len(trace["actions"]) == 2
    assert trace["actions"][0]["target"]["name"] == "Search catalog"
    assert trace["actions"][0]["submit"] is True
    assert trace["actions"][1]["target"]["name"] == "Add item"
    assert trace["actions"][1]["target"]["playwright_locator"] == "getByText('Add item').first()"

    bad_observations = {
        "status": "observed",
        "actions": [
            {
                **observations["actions"][0],
                "target": {
                    "id": "99",
                    "ref": "f9e999",
                    "role": "textbox",
                    "name": "Fabricated",
                },
            }
        ],
    }
    with pytest.raises(ValueError, match="not bound to its observed AX state"):
        compact_workflow_trace(bad_observations)


def test_ir_compiler_preserves_submit_enter_and_omits_when_false(tmp_path):
    import json
    import subprocess
    from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files

    def _compile_and_emit(submit_flag: bool, sub_dir: str):
        trace = {
            "status": "observed",
            "actions": [
                {
                    "sequence": 0,
                    "action": "type",
                    "target": {
                        "role": "combobox",
                        "name": "Filter items",
                        "playwright_locator": "getByRole('combobox', { name: 'Filter items' })",
                    },
                    "value": "alpha",
                    "submit": submit_flag,
                    "before_url": "https://example.com/items",
                    "after_url": "https://example.com/items?q=alpha" if submit_flag else "https://example.com/items",
                    "before_snapshot": "- main:\n  - combobox \"Filter items\" [ref=e1]\n",
                    "after_snapshot": "- main:\n  - combobox \"Filter items\" [ref=e1]: \"alpha\"\n  - heading \"Filtered Items\" [ref=e2]\n",
                    "semantic_delta": {"added": [{"role": "heading", "name": "Filtered Items"}]},
                    "rendered_text_delta": {"added": ["Filtered Items"]},
                }
            ],
        }
        ir = compile_trace_to_test_plan_ir(
            module_name="https://example.com/items",
            class_name="ItemsPage",
            test_title="FR-TEST: Filter items and verify results.",
            compact_trace=trace,
            workflow_outcomes=[{"outcome_id": "O1", "requested": "Filter items and verify results.", "assertion_required": True}],
            base_url="https://example.com/items",
        )
        pom_path = tmp_path / sub_dir / "pages" / "ItemsPage.ts"
        spec_path = tmp_path / sub_dir / "tests" / "items.spec.ts"
        emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
        return pom_path, spec_path, pom_path.read_text(encoding="utf-8")

    pom_submit, spec_submit, pom_code_submit = _compile_and_emit(True, "with_submit")
    assert ".click();" in pom_code_submit
    assert '.fill("alpha");' in pom_code_submit
    assert '.press("Enter");' in pom_code_submit

    ast_res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_submit), str(spec_submit)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ast_res.returncode == 0, f"AST validator failed: {ast_res.stdout} {ast_res.stderr}"

    _, _, pom_code_no_submit = _compile_and_emit(False, "without_submit")
    assert '.fill("alpha");' in pom_code_no_submit
    assert '.press("Enter")' not in pom_code_no_submit



def test_o1_provenance_gate_accepts_state_transition_when_ablation_killed_and_rejects_survived():
    from utils.assertion_policy import inspect_assertions, inspect_outcome_assertion_coverage

    spec_src = """
import { expect } from '@playwright/test';
import { test } from "./_qa/failure_observation";
import { FormsPostPage } from '../pages/forms_postPage';
test("FR-WORKFLOW-1: Submit form and verify response.", async ({ page }) => {
  const formsPostPage = new FormsPostPage(page);
  await page.goto("https://example.com/forms/post");
  await formsPostPage.executeWorkflow();
  // [PROVENANCE: STATE_TRANSITION] O2: Verify navigated to /post
  await expect(page).toHaveURL(/\\/post/i);
  // [PROVENANCE: OBSERVED_OUTCOME] O3: Persistence readback
  await expect(formsPostPage.readbackCustomerNameTextbox).toBeVisible();
});
""".strip()

    outcomes = [
        {
            "outcome_id": "O1",
            "requested": "Submit form and verify response is visible.",
            "assertion_required": True,
        }
    ]
    manifest = inspect_assertions(spec_src)

    killed = inspect_outcome_assertion_coverage(spec_src, outcomes, manifest, ablation_verdict="KILLED")
    assert killed["passed"] is True, f"Expected KILLED ablation + STATE_TRANSITION to satisfy O1: {killed}"
    assert killed["errors"] == []

    for bad_verdict in ("SURVIVED", "SKIPPED", "ERROR", None):
        failed = inspect_outcome_assertion_coverage(spec_src, outcomes, manifest, ablation_verdict=bad_verdict)
        assert failed["passed"] is False, f"Expected fail-closed for ablation_verdict={bad_verdict!r}"
        assert any("O1" in err for err in failed["errors"])


def test_ir_compiler_heading_intent_resolves_primary_h1_over_body_substring(tmp_path):
    from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files

    before_snap = '- main:\n  - searchbox "Search Encyclopedia" [ref=e1]\n'
    after_snap = (
        '- main:\n'
        '  - heading "Ada Lovelace" [level=1] [ref=e10]\n'
        '  - region:\n'
        '    - text: Main article:\n'
        '    - link "Analytical Engine" [ref=e12]\n'
    )
    trace = {
        "status": "observed",
        "initial_snapshot": before_snap,
        "snapshots": [before_snap, after_snap],
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "target": {
                    "role": "searchbox",
                    "name": "Search Encyclopedia",
                    "playwright_locator": "getByRole('searchbox', { name: 'Search Encyclopedia' })",
                },
                "value": "Ada Lovelace",
                "submit": True,
                "before_url": "https://example.org/",
                "after_url": "https://example.org/wiki/Ada_Lovelace",
                "before_snapshot": before_snap,
                "after_snapshot": after_snap,
                "observed_primary_headings": [{"role": "heading", "name": "Ada Lovelace"}],
                "semantic_delta": {
                    "added": [
                        {"role": "heading", "name": "Ada Lovelace"},
                        {"role": "text", "name": "Main article:"},
                    ]
                },
                "rendered_text_delta": {"added": ["Ada Lovelace", "Main article:"]},
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.org/",
        class_name="HomePage",
        test_title="FR-WORKFLOW-1: Search for 'Ada Lovelace', open the Ada Lovelace article, and verify the main article heading is visible.",
        compact_trace=trace,
        workflow_outcomes=[
            {
                "outcome_id": "O1",
                "requested": "Search for 'Ada Lovelace', open the Ada Lovelace article, and verify the main article heading is visible.",
                "assertion_required": True,
            }
        ],
        base_url="https://example.org/",
    )
    pom_path = tmp_path / "pages" / "HomePage.ts"
    spec_path = tmp_path / "tests" / "home.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    pom_code = pom_path.read_text(encoding="utf-8")
    spec_code = spec_path.read_text(encoding="utf-8")

    assert 'getByRole("heading", { name: "Ada Lovelace"' in pom_code
    assert 'Main article:' not in pom_code
    assert 'mainArticleText' not in spec_code
    assert 'adaLovelaceHeading' in spec_code


def test_progress_fingerprint_unchanged_page_stalls_to_gap():
    from agents.explorer_v2.ledger import ExplorerV2Decision, ProgressLedger, compute_state_fingerprint
    from agents.explorer_v2.perception import LosslessPerception

    snap = """Page URL: https://example.com/catalog
- main:
  - button "Apply" [ref=e1]
  - button "Reset" [ref=e2]
"""
    ctrls = LosslessPerception(None, "https://example.com").parse_controls(snap, "https://example.com/catalog")
    fp1 = compute_state_fingerprint("https://example.com/catalog", snap, ctrls)
    # Different ephemeral ref IDs but identical page state must produce the same fingerprint
    snap_rerender = snap.replace("e1", "e91").replace("e2", "e92")
    ctrls_rerender = LosslessPerception(None, "https://example.com").parse_controls(snap_rerender, "https://example.com/catalog")
    fp2 = compute_state_fingerprint("https://example.com/catalog", snap_rerender, ctrls_rerender)
    assert fp1 == fp2

    ledger = ProgressLedger()
    dec1 = ExplorerV2Decision(action="click", target_id=0, reason="Click Apply")
    dec2 = ExplorerV2Decision(action="click", target_id=1, reason="Click Reset")
    msg1 = ledger.record_step_outcome(dec1, "click", True, before_fp=fp1, after_fp=fp2)
    assert msg1 is not None and msg1 != "TERMINATE_GAP"
    assert ledger.n_stalls == 1

    msg2 = ledger.record_step_outcome(dec2, "click", True, before_fp=fp1, after_fp=fp2)
    assert msg2 is not None and msg2 != "TERMINATE_GAP"
    assert ledger.n_stalls == 2

    msg3 = ledger.record_step_outcome(dec2, "click", True, before_fp=fp1, after_fp=fp2)
    assert msg3 == "TERMINATE_GAP"
    assert ledger.n_stalls == 3
    assert "unchanged page state fingerprint" in ledger.gap_reason.lower()


def test_progress_fingerprint_same_url_modal_and_cart_change_recognized_as_progress():
    from agents.explorer_v2.ledger import ExplorerV2Decision, ProgressLedger, compute_state_fingerprint
    from agents.explorer_v2.perception import LosslessPerception

    url = "https://example.com/shop"
    snap_initial = """Page URL: https://example.com/shop
- main:
  - button "Add Item" [ref=e1]
  - region "Cart":
    - status: 0 items
"""
    snap_modal = """Page URL: https://example.com/shop
- main:
  - button "Add Item" [ref=e1]
  - region "Cart":
    - status: 1 item
- dialog "Added to Cart":
  - button "Continue" [ref=e20]
"""
    snap_after_modal = """Page URL: https://example.com/shop
- main:
  - button "Add Item" [ref=e1]
  - region "Cart":
    - status: 1 item
"""
    fp0 = compute_state_fingerprint(url, snap_initial, LosslessPerception(None, "https://example.com").parse_controls(snap_initial, url))
    fp1 = compute_state_fingerprint(url, snap_modal, LosslessPerception(None, "https://example.com").parse_controls(snap_modal, url))
    fp2 = compute_state_fingerprint(url, snap_after_modal, LosslessPerception(None, "https://example.com").parse_controls(snap_after_modal, url))

    assert fp0.url == fp1.url == fp2.url
    assert fp0.modal_state_hash != fp1.modal_state_hash
    assert fp0.container_state_hash != fp1.container_state_hash
    assert fp1.modal_state_hash != fp2.modal_state_hash

    ledger = ProgressLedger()
    ledger.n_stalls = 1
    dec_open = ExplorerV2Decision(action="click", target_id=0, reason="Add item")
    assert ledger.record_step_outcome(dec_open, "click", False, before_fp=fp0, after_fp=fp1) is None
    assert ledger.n_stalls == 0

    dec_close = ExplorerV2Decision(action="click", target_id=1, reason="Close modal")
    assert ledger.record_step_outcome(dec_close, "click", False, before_fp=fp1, after_fp=fp2) is None
    assert ledger.n_stalls == 0


def test_progress_fingerprint_repeated_waits_bounded_to_diagnosable_gap():
    snap = """Page URL: https://example.com/cart
- main:
  - heading "Cart Summary" [ref=e1]
  - button "Checkout" [ref=e2]
"""
    mcp = _FakeMCP([snap, snap, snap, snap])
    decs = iter([
        {"action": "wait", "wait_seconds": 1.0, "reason": "Wait for cart hydration"},
        {"action": "wait", "wait_seconds": 2.0, "reason": "Wait again for cart"},
        {"action": "wait", "wait_seconds": 3.0, "reason": "Wait a third time"},
    ])

    async def _dec(_prompt: str, _schema: dict) -> dict:
        return next(decs)

    obs = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/cart", decision_fn=_dec).run(
            "https://example.com/cart",
            "Open cart and verify items are listed.",
        )
    )
    assert obs["status"] == "gap"
    assert "wait" in obs["gap"].lower()
    assert len([c for c in mcp.calls if c[0] == "browser_wait_for"]) <= 2


def test_premature_finish_rejected_until_multistep_milestones_complete():
    snap0 = """Page URL: https://example.com/tasks
- main:
  - textbox "New Task" [ref=e1]
"""
    snap1 = """Page URL: https://example.com/tasks
- main:
  - textbox "New Task" [ref=e1]
  - list:
    - listitem:
      - checkbox "Complete Task" [ref=e2]
      - text: Write Design Doc
"""
    snap2 = """Page URL: https://example.com/tasks
- main:
  - textbox "New Task" [ref=e1]
  - list:
    - listitem:
      - checkbox "Complete Task" [checked] [ref=e2]
      - text: Write Design Doc
      - button "Delete" [ref=e3]
"""
    snap3 = """Page URL: https://example.com/tasks
- main:
  - textbox "New Task" [ref=e1]
"""
    mcp = _FakeMCP([snap0, snap1, snap2, snap3])
    prompts: list[str] = []
    decs = iter([
        {"action": "type", "target_id": 0, "text": "Write Design Doc", "submit": True, "reason": "Create task"},
        {
            "action": "finish",
            "goal_achieved": False,
            "is_request_satisfied": True,
            "success": True,
            "memory": "Created task. Next steps: mark completed and delete it.",
            "reason": "Task created",
        },
        {"action": "click", "target_id": 1, "reason": "Mark task completed"},
        {"action": "click", "target_id": 2, "reason": "Delete completed task"},
        {
            "action": "finish",
            "goal_achieved": True,
            "is_request_satisfied": True,
            "success": True,
            "memory": "Created, completed, and deleted task.",
            "reason": "All workflow steps complete",
        },
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts.append(prompt)
        return next(decs)

    obs = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/tasks", decision_fn=_dec).run(
            "https://example.com/tasks",
            "Create a task named 'Write Design Doc', mark it completed, delete the task, and verify it is removed.",
        )
    )
    assert obs["status"] == "observed"
    assert len(obs["actions"]) == 3
    assert any("PREMATURE_FINISH_REJECTED" in p for p in prompts)


def test_focused_snapshot_excerpt_surfaces_main_results_past_large_header():
    from agents.explorer_v2.perception import LosslessPerception, build_focused_snapshot_excerpt

    header_chrome = "\n".join(
        f'  - link "Category Nav Link {i:03d}" [ref=e{i}]' for i in range(1, 140)
    )
    snap = (
        "Page URL: https://example.com/catalog?q=Jacket\n"
        "- banner:\n"
        f"{header_chrome}\n"
        "- heading \"Matching Catalog Results\" [level=2] [ref=e500]\n"
        "- generic [ref=e501]:\n"
        "  - heading \"$49\" [level=2] [ref=e502]\n"
        "  - paragraph [ref=e503]: Field Jacket\n"
        "  - generic [ref=e504] [cursor=pointer]:\n"
        "    - text: Add item\n"
        "- generic [ref=e510]:\n"
        "  - heading \"$79\" [level=2] [ref=e511]\n"
        "  - paragraph [ref=e512]: Rain Coat\n"
        "  - generic [ref=e513] [cursor=pointer]:\n"
        "    - text: Add item\n"
    )
    assert "Matching Catalog Results" not in snap[:3000]
    excerpt = build_focused_snapshot_excerpt(
        snap,
        "Search for 'Jacket', verify matching results appear, add an item to cart.",
        max_chars=4500,
    )
    assert "Matching Catalog Results" in excerpt
    assert "Field Jacket" in excerpt
    assert "Add item" in excerpt

    ctrls = LosslessPerception(None, "https://example.com").parse_controls(snap, "https://example.com/catalog?q=Jacket")
    add_ctrls = [c for c in ctrls if c["name"] == "Add item"]
    assert len(add_ctrls) == 2
    assert add_ctrls[0]["container_anchor_text"] == "Field Jacket"
    assert add_ctrls[1]["container_anchor_text"] == "Rain Coat"


def test_finish_rejected_when_milestone_lacks_execution_evidence_despite_high_action_count_and_optimistic_memory():
    snap0 = """Page URL: https://example.com/board
- main:
  - textbox "New Task" [ref=e1]
  - button "Help" [ref=e2]
  - button "Info" [ref=e3]
"""
    snap1 = """Page URL: https://example.com/board
- main:
  - textbox "New Task" [ref=e1]
  - button "Help" [ref=e2]
  - button "Info" [ref=e3]
  - list:
    - listitem:
      - checkbox "Complete Task" [ref=e4]
      - text: Ship Spec
"""
    snap1_help = """Page URL: https://example.com/board
- main:
  - textbox "New Task" [ref=e1]
  - button "Help" [ref=e2]
  - button "Info" [ref=e3]
  - status: Help opened
  - list:
    - listitem:
      - checkbox "Complete Task" [ref=e4]
      - text: Ship Spec
"""
    snap2 = """Page URL: https://example.com/board
- main:
  - textbox "New Task" [ref=e1]
  - button "Help" [ref=e2]
  - button "Info" [ref=e3]
  - list:
    - listitem:
      - checkbox "Complete Task" [checked] [ref=e4]
      - text: Ship Spec
      - button "Delete" [ref=e5]
"""
    snap2_info = """Page URL: https://example.com/board
- main:
  - textbox "New Task" [ref=e1]
  - button "Help" [ref=e2]
  - button "Info" [ref=e3]
  - status: Info opened
  - list:
    - listitem:
      - checkbox "Complete Task" [checked] [ref=e4]
      - text: Ship Spec
      - button "Delete" [ref=e5]
"""
    snap3 = """Page URL: https://example.com/board
- main:
  - textbox "New Task" [ref=e1]
  - button "Help" [ref=e2]
  - button "Info" [ref=e3]
"""
    mcp = _FakeMCP([snap0, snap1, snap1_help, snap2, snap2_info, snap3])
    prompts: list[str] = []
    decs = iter([
        {"action": "type", "target_id": 0, "text": "Ship Spec", "submit": True, "reason": "Create task"},
        {"action": "click", "target_id": 1, "reason": "Open help panel"},
        {"action": "click", "target_id": 3, "reason": "Mark task completed"},
        {"action": "click", "target_id": 2, "reason": "Open info panel"},
        # 4 actions executed (> 3 milestones!) and optimistic LLM memory, but M3 (delete) has NO execution evidence
        {
            "action": "finish",
            "goal_achieved": True,
            "is_request_satisfied": True,
            "success": True,
            "memory": "All workflow steps including deletion are completely finished!",
            "reason": "Everything is done",
        },
        {"action": "click", "target_id": 4, "reason": "Delete the completed task now"},
        {
            "action": "finish",
            "goal_achieved": True,
            "is_request_satisfied": True,
            "success": True,
            "memory": "Deleted task and verified removal.",
            "reason": "All milestones now satisfied with evidence",
        },
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts.append(prompt)
        return next(decs)

    obs = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/board", decision_fn=_dec).run(
            "https://example.com/board",
            "Create a task named 'Ship Spec', mark it completed, and delete the task.",
        )
    )
    assert obs["status"] == "observed"
    assert len(obs["actions"]) == 5
    assert any("PREMATURE_FINISH_REJECTED" in p and "M3" in p for p in prompts)


def test_semantic_repeat_guard_catches_same_button_across_changing_mcp_refs():
    guards = ToolGuards("https://example.com")
    url = "https://example.com/catalog?q=Top"

    d1 = guards.before_tool_call("click", {"role": "button", "name": "Search", "ref": "f1e41"}, url)
    d2 = guards.before_tool_call("click", {"role": "button", "name": "Search", "ref": "f2e41"}, url)
    d3 = guards.before_tool_call("click", {"role": "button", "name": "Search", "ref": "f3e41"}, url)

    assert d1.allowed is True and d1.code == "OK"
    assert d2.allowed is False and d2.code == "REPEAT_CYCLE_WARNING"
    assert d3.allowed is False and d3.code == "REPEAT_CYCLE_BLOCKED"


def test_semantic_repeat_guard_allows_sibling_add_to_cart_in_distinct_containers():
    guards = ToolGuards("https://example.com")
    url = "https://example.com/catalog?q=Bag"

    prod_a = {
        "role": "generic",
        "name": "Add to cart",
        "ref": "f1e106",
        "container_anchor_text": "Canvas Backpack",
    }
    prod_b = {
        "role": "generic",
        "name": "Add to cart",
        "ref": "f1e140",
        "container_anchor_text": "Travel Duffel",
    }

    da = guards.before_tool_call("click", prod_a, url)
    db = guards.before_tool_call("click", prod_b, url)
    assert da.allowed is True and da.code == "OK"
    assert db.allowed is True and db.code == "OK"


def test_meaningful_state_transition_resets_repeat_evaluation_while_unchanged_waits_stay_bounded():
    from agents.explorer_v2.ledger import ProgressLedger, compute_state_fingerprint
    from agents.explorer_v2.perception import LosslessPerception

    url = "https://example.com/shop"
    snap_modal = """Page URL: https://example.com/shop
- main:
  - button "Add Item" [ref=e1]
- dialog "Added":
  - button "Continue Shopping" [ref=e20]
"""
    snap_closed = """Page URL: https://example.com/shop
- main:
  - button "Add Item" [ref=e1]
"""
    lp = LosslessPerception(None, url)
    fp_modal = compute_state_fingerprint(url, snap_modal, lp.parse_controls(snap_modal, url))
    fp_closed = compute_state_fingerprint(url, snap_closed, lp.parse_controls(snap_closed, url))

    guards = ToolGuards("https://example.com")
    modal_btn = {"role": "button", "name": "Continue Shopping", "ref": "e20"}
    assert guards.before_tool_call("click", modal_btn, url).allowed is True
    # Modal closes (meaningful modal_state_hash transition) -> repeat evaluation resets for fresh modal open
    guards.on_state_transition(fp_modal, fp_closed)
    assert guards.before_tool_call("click", modal_btn, url).allowed is True

    # Repeated unchanged waits stay strictly bounded in ProgressLedger
    ledger = ProgressLedger(max_consecutive_waits=2)
    w1 = ledger.record_wait_outcome(fp_closed, fp_closed)
    assert w1 is not None and w1 != "TERMINATE_GAP"
    w2 = ledger.record_wait_outcome(fp_closed, fp_closed)
    assert w2 == "TERMINATE_GAP"
    assert "bounded wait limit" in ledger.gap_reason.lower()
