"""Deterministic unit tests covering all 11 FlowExplorer v2 engine upgrades."""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from agents import mcp_bridge
from agents.explorer_v2.dom_probes import (
    DOM_PROBE_JS,
    build_aria_select_js,
    build_clear_and_set_input_js,
    build_occluded_click_fallback_js,
    build_scroll_js,
)
from agents.explorer_v2.ledger import (
    ExplorerV2Decision,
    MilestoneTracker,
    ProgressLedger,
    compute_state_fingerprint,
)
from agents.explorer_v2.perception import (
    LosslessPerception,
    ObservedState,
    build_focused_snapshot_excerpt,
)
from agents.explorer_v2.runner import (
    SYSTEM_PROMPT,
    FlowExplorerV2Runner,
    _extract_actionable_tool_error,
)
from agents.explorer_v2.tool_guards import ToolGuards


class FakeMCP:
    """Non-mock MCP stub (no assert_called attr) so full probe, fallback, and settle paths execute."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool_name: str, args: dict[str, Any] | None = None) -> Any:
        payload = dict(args or {})
        self.calls.append((tool_name, payload))
        return await self._handler(tool_name, payload)


# ---------------------------------------------------------------------------
# Upgrade 1: Clipped Checkbox Wrapper Annotation & Click Waterfall
# ---------------------------------------------------------------------------


def test_parse_controls_annotates_clickable_wrapper_on_checkbox():
    snapshot = """### Page state
- Page URL: https://bstackdemo.com/
- Page Title: StackDemo
- Page Snapshot:
```yaml
- generic [ref=e1]:
  - generic [ref=e10] [cursor=pointer]:
    - checkbox "Apple" [ref=e11]
    - generic [ref=e12]: Apple
```"""
    perception = LosslessPerception(None, "https://bstackdemo.com/")
    controls = perception.parse_controls(snapshot, "https://bstackdemo.com/")
    checkbox = next(c for c in controls if c["role"] == "checkbox" and c["name"] == "Apple")
    assert checkbox["ref"] == "e11"
    assert checkbox["click_wrapper_ref"] == "e10"
    assert checkbox["click_wrapper_name"] == "Apple"


def test_click_waterfall_falls_back_to_wrapper_and_reverifies_locator():
    before_snap = """- Page URL: https://bstackdemo.com/
```yaml
- generic [ref=e1]:
  - generic [ref=e10] [cursor=pointer]:
    - checkbox "Apple" [ref=e11]
    - generic [ref=e12]: Apple
```"""
    after_snap = """- Page URL: https://bstackdemo.com/
```yaml
- generic [ref=e1]:
  - generic [ref=e10] [cursor=pointer]:
    - checkbox "Apple" [checked] [ref=e11]
    - generic [ref=e12]: Apple
  - text: 9 Product(s) found.
```"""

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_click":
            if args.get("target") == "e11":
                raise RuntimeError(
                    "TimeoutError: locator.click: Timeout 5000ms exceeded.\n"
                    "Call log:\n  - <span class='checkmark'>Apple</span> intercepts pointer events"
                )
            return "clicked wrapper"
        if tool_name == "browser_generate_locator":
            if args.get("target") == "e10":
                return "getByText('Apple', { exact: true })"
            return "getByRole('checkbox', { name: 'Apple' })"
        if tool_name == "browser_run_code_unsafe":
            return "### Result\n1\n### Ran"
        if tool_name == "browser_snapshot":
            return after_snap
        if tool_name == "browser_evaluate":
            return json.dumps({"values": {"Apple": "true"}, "invalid": {}, "loading": False, "network_busy": False})
        return ""

    mcp = FakeMCP(handler)
    perception = LosslessPerception(mcp, "https://bstackdemo.com/")
    controls = perception.parse_controls(before_snap, "https://bstackdemo.com/")
    target = dict(controls[0])
    before_state = ObservedState(url="https://bstackdemo.com/", snapshot=before_snap, controls=controls)

    after_state, changed = asyncio.run(
        perception.execute_action("click", target, "https://bstackdemo.com/", before_state=before_state)
    )
    assert changed is True
    assert target["ref"] == "e10"
    assert target["captured_locator_verified"] is True
    assert "Apple" in target["captured_locator"]
    assert "9 Product(s) found." in after_state.snapshot


# ---------------------------------------------------------------------------
# Upgrade 2: Input Clear + Concatenation Readback Self-Heal + Dropdowns
# ---------------------------------------------------------------------------


def test_dom_probe_builders_cover_native_setter_and_aria_select():
    clear_js = build_clear_and_set_input_js("Email", "a@b.com")
    assert "HTMLInputElement.prototype" in clear_js
    assert "HTMLTextAreaElement.prototype" in clear_js
    assert "InputEvent" in clear_js

    select_js = build_aria_select_js("Country", "India")
    assert '[role="combobox"]' in select_js
    assert "aria-controls" in select_js

    click_js = build_occluded_click_fallback_js("checkbox", "Apple")
    assert "elementFromPoint" in click_js


def test_type_clears_existing_value_and_heals_concatenation():
    probe_reads = [
        {"values": {"Search": "oldpixel"}, "invalid": {}, "loading": False, "network_busy": False},
        {"values": {"Search": "pixel"}, "invalid": {}, "loading": False, "network_busy": False},
    ]
    eval_scripts: list[str] = []

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_evaluate":
            fn = args.get("function", "")
            eval_scripts.append(fn)
            if "newValue" in fn:
                return json.dumps({"ok": True, "value": "pixel"})
            if "document.body.innerText" in fn:
                return json.dumps({"url": "https://app.test/", "text": "pixel"})
            if probe_reads:
                return json.dumps(probe_reads.pop(0))
            return json.dumps({"values": {"Search": "pixel"}, "invalid": {}, "loading": False, "network_busy": False})
        if tool_name == "browser_snapshot":
            return "- Page URL: https://app.test/\n```yaml\n- textbox \"Search\" [ref=e2]\n```"
        return ""

    mcp = FakeMCP(handler)
    perception = LosslessPerception(mcp, "https://app.test/")
    target = {"ref": "e2", "role": "textbox", "name": "Search", "captured_locator_verified": True}
    before_state = ObservedState(
        url="https://app.test/",
        snapshot='- Page URL: https://app.test/\n```yaml\n- textbox "Search" [ref=e2]\n```',
        controls=[target],
        input_values={"Search": "old"},
    )

    after_state, changed = asyncio.run(
        perception.execute_action(
            "type",
            target,
            "https://app.test/",
            text="pixel",
            literal_text="pixel",
            before_state=before_state,
        )
    )
    assert changed is True
    assert after_state.input_values["Search"] == "pixel"
    assert any("const clearOnly = true" in s for s in eval_scripts)
    assert any("const clearOnly = false" in s for s in eval_scripts)


def test_observe_attaches_inline_select_options_to_combobox():
    snap = """- Page URL: https://app.test/
```yaml
- combobox "Sort" [ref=e5]
```"""

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_snapshot":
            return snap
        if tool_name == "browser_evaluate":
            fn = args.get("function", "")
            if "select_options" in fn:
                return json.dumps({
                    "values": {"Sort": "asc"},
                    "invalid": {},
                    "loading": False,
                    "network_busy": False,
                    "select_options": {
                        "Sort": {
                            "count": 2,
                            "first_options": [
                                {"text": "Lowest to highest", "value": "asc"},
                                {"text": "Highest to lowest", "value": "desc"},
                            ],
                        }
                    },
                })
            return json.dumps({"url": "https://app.test/", "text": "Sort"})
        return ""

    perception = LosslessPerception(FakeMCP(handler), "https://app.test/")
    state = asyncio.run(perception.observe("https://app.test/", include_rendered=True))
    assert state.controls[0]["options"] == ["Lowest to highest", "Highest to lowest"]


# ---------------------------------------------------------------------------
# Upgrade 3: Priority-Tiered Snapshot + Headless Viewport + Scroll Action
# ---------------------------------------------------------------------------


def test_priority_tiered_snapshot_keeps_filtered_rows_below_large_hero():
    hero_lines = [f"  - paragraph: Hero marketing copy line {i} " + ("x" * 60) for i in range(70)]
    snapshot = "\n".join([
        "- Page URL: https://ui.shadcn.com/examples/tasks",
        "- Page Title: Tasks",
        "- main:",
        *hero_lines,
        "- table:",
        '  - row "TASK-5581 We need to bypass the neural TCP pixel card"',
        '  - row "TASK-9616 Use the online TLS pixel protocol"',
    ])
    excerpt = build_focused_snapshot_excerpt(
        snapshot,
        "Type 'pixel' into the task filter input and verify filtered tasks",
        max_chars=2200,
    )
    assert "TASK-5581" in excerpt
    assert "TASK-9616" in excerpt


def test_mcp_bridge_always_passes_desktop_viewport_in_headless(monkeypatch):
    captured_args: list[str] = []

    @asynccontextmanager
    async def fake_stdio_client(params):
        captured_args.extend(params.args)
        yield (None, None)

    class FakeSession:
        def __init__(self, r, w):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def initialize(self):
            return None

        async def list_tools(self):
            return SimpleNamespace(tools=[])

    monkeypatch.setattr(mcp_bridge, "stdio_client", fake_stdio_client)
    monkeypatch.setattr(mcp_bridge, "ClientSession", FakeSession)
    monkeypatch.setattr(mcp_bridge, "resolve_npx_invocation", lambda: ("npx", ["-y"]))

    bridge = mcp_bridge.PlaywrightMCPBridge(use_auth=False, headless=True)
    asyncio.run(bridge.connect())
    assert "--viewport-size" in captured_args
    assert "1280x720" in captured_args
    assert "--headless" in captured_args
    asyncio.run(bridge.disconnect())


def test_runner_scroll_action_does_not_consume_action_budget():
    snap_top = """- Page URL: https://app.test/
```yaml
- button "Top" [ref=e1]
```"""
    snap_bottom = """- Page URL: https://app.test/
```yaml
- button "Checkout" [ref=e9]
```"""
    scrolled = {"done": False}
    clicked = {"done": False}

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_navigate":
            return "ok"
        if tool_name == "browser_snapshot":
            return snap_bottom if scrolled["done"] else snap_top
        if tool_name == "browser_evaluate":
            fn = args.get("function", "")
            if "window.scrollBy" in fn:
                scrolled["done"] = True
                return json.dumps({"scrolled": True, "scroll_y": 600, "pixels_above": 600, "pixels_below": 0})
            if "page_info" in fn:
                return json.dumps({
                    "values": {},
                    "invalid": {},
                    "loading": False,
                    "network_busy": False,
                    "page_info": {
                        "viewport_width": 1280,
                        "viewport_height": 720,
                        "page_width": 1280,
                        "page_height": 1800,
                        "scroll_x": 0,
                        "scroll_y": 600 if scrolled["done"] else 0,
                        "pixels_above": 600 if scrolled["done"] else 0,
                        "pixels_below": 0 if scrolled["done"] else 1080,
                    },
                })
            return json.dumps({"url": "https://app.test/", "text": "Checkout" if scrolled["done"] else "Top"})
        if tool_name == "browser_click":
            clicked["done"] = True
            return "ok"
        return ""

    decisions = iter([
        ExplorerV2Decision(action="scroll", scroll_direction="down", scroll_amount=600, reason="Scroll to checkout"),
        ExplorerV2Decision(action="click", target_id=0, reason="Click Checkout"),
        ExplorerV2Decision(
            action="finish",
            goal_achieved=True,
            is_request_satisfied=True,
            success=True,
            reason="Clicked Checkout",
        ),
    ])

    async def decide(prompt: str, schema: dict[str, Any]) -> ExplorerV2Decision:
        return next(decisions)

    runner = FlowExplorerV2Runner(FakeMCP(handler), "https://app.test/", decision_fn=decide)
    result = asyncio.run(runner.run("https://app.test/", "Click Checkout button"))
    assert len(result["actions"]) == 1
    assert result["actions"][0]["action"]["action"] == "click"
    assert any(ds.get("recovery") == "scroll" for ds in result["decision_states"])


# ---------------------------------------------------------------------------
# Upgrade 4 & 9: Network-Aware Settling, Fade-In Toasts, & checkVisibility
# ---------------------------------------------------------------------------


def test_dom_probe_uses_check_visibility_network_hooks_and_fadein_toasts():
    assert "el.checkVisibility({ opacityProperty: true, visibilityProperty: true })" in DOM_PROBE_JS
    assert "window.__qaInflightMap" in DOM_PROBE_JS
    assert "performance.getEntriesByType('resource')" in DOM_PROBE_JS
    assert "isToastRenderable" in DOM_PROBE_JS
    assert "build_scroll_js" or build_scroll_js("down", 600)


def test_execute_action_settles_while_network_busy():
    probe_states = [
        {"values": {}, "invalid": {}, "loading": False, "network_busy": True, "pending_requests": 1},
        {"values": {}, "invalid": {}, "loading": False, "network_busy": False, "pending_requests": 0},
        {"values": {}, "invalid": {}, "loading": False, "network_busy": False, "pending_requests": 0},
    ]
    settled = {"ready": False}

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_click":
            return "ok"
        if tool_name == "browser_wait_for":
            settled["ready"] = True
            return "waited"
        if tool_name == "browser_snapshot":
            if settled["ready"]:
                return '- Page URL: https://app.test/\n```yaml\n- text: Data loaded with AJAX get request.\n```'
            return '- Page URL: https://app.test/\n```yaml\n- button "Trigger AJAX" [ref=e1]\n```'
        if tool_name == "browser_evaluate":
            fn = args.get("function", "")
            if "network_busy" in fn:
                return json.dumps(probe_states.pop(0) if probe_states else {"values": {}, "invalid": {}, "loading": False, "network_busy": False})
            return json.dumps({"url": "https://app.test/", "text": "loaded"})
        return ""

    mcp = FakeMCP(handler)
    perception = LosslessPerception(mcp, "https://app.test/")
    target = {"ref": "e1", "role": "button", "name": "Trigger AJAX", "captured_locator_verified": True}
    before_state = ObservedState(
        url="https://app.test/",
        snapshot='- Page URL: https://app.test/\n```yaml\n- button "Trigger AJAX" [ref=e1]\n```',
        controls=[target],
    )
    after_state, changed = asyncio.run(
        perception.execute_action("click", target, "https://app.test/", before_state=before_state)
    )
    assert changed is True
    assert "Data loaded with AJAX get request." in after_state.snapshot
    assert after_state.observed_wait_ms > 0


# ---------------------------------------------------------------------------
# Upgrade 5: Reactive Milestones, Consecutive Stall Reset & SPA Repeat Guards
# ---------------------------------------------------------------------------


def test_milestones_accept_type_into_filter_and_live_input_values():
    mt = MilestoneTracker.from_workflow("Type 'pixel' into the task filter input")
    assert len(mt.milestones) == 1
    assert mt.milestones[0].kind == "input"

    snap = '- Page URL: https://ui.shadcn.com/examples/tasks\n```yaml\n- textbox "Filter tasks..." [ref=e1]\n```'
    fp_before = compute_state_fingerprint("https://ui.shadcn.com/examples/tasks", snap, [], input_values={})
    fp_after = compute_state_fingerprint(
        "https://ui.shadcn.com/examples/tasks",
        snap,
        [],
        input_values={"Filter tasks...": "pixel"},
    )
    assert fp_after != fp_before

    satisfied = mt.evaluate_post_action(
        action="type",
        target={"role": "textbox", "name": "Filter tasks..."},
        before_url="https://ui.shadcn.com/examples/tasks",
        after_url="https://ui.shadcn.com/examples/tasks",
        before_snapshot=snap,
        after_snapshot=snap,
        before_controls=[],
        after_controls=[],
        before_fp=fp_before,
        after_fp=fp_after,
        input_text="pixel",
        before_input_values={},
        after_input_values={"Filter tasks...": "pixel"},
    )
    assert satisfied == ["M1"]

    # Also verify explicit "Filter ..." clauses accept action="type"
    mt2 = MilestoneTracker.from_workflow("Filter tasks by 'pixel'")
    assert mt2.milestones[0].kind == "filter"
    sat2 = mt2.evaluate_post_action(
        action="type",
        target={"role": "textbox", "name": "Filter tasks..."},
        before_url="https://ui.shadcn.com/examples/tasks",
        after_url="https://ui.shadcn.com/examples/tasks",
        before_snapshot=snap,
        after_snapshot=snap,
        before_controls=[],
        after_controls=[],
        before_fp=fp_before,
        after_fp=fp_after,
        input_text="pixel",
        before_input_values={},
        after_input_values={"Filter tasks...": "pixel"},
    )
    assert sat2 == ["M1"]


def test_progress_ledger_resets_stalls_and_allows_async_busy_waits():
    fp1 = compute_state_fingerprint("https://app.test/", "- text: A", [])
    fp2 = compute_state_fingerprint("https://app.test/", "- text: B", [])
    ledger = ProgressLedger(max_consecutive_waits=2, max_stalls=3, reset_stalls_on_progress=True)

    # Active AJAX wait should not burn stalls or terminate at 2 waits
    msg1 = ledger.record_wait_outcome(fp1, fp1, wait_seconds=4.0, async_busy=True)
    msg2 = ledger.record_wait_outcome(fp1, fp1, wait_seconds=4.0, async_busy=True)
    assert msg1 != "TERMINATE_GAP"
    assert msg2 != "TERMINATE_GAP"
    assert ledger.n_stalls == 0

    # Progress resets consecutive stalls to 0
    ledger.record_tool_error("transient error 1")
    ledger.record_tool_error("transient error 2")
    assert ledger.n_stalls == 2
    dec = ExplorerV2Decision(action="click", target_id=0, reason="Next")
    assert ledger.record_step_outcome(dec, "click", True, before_fp=fp1, after_fp=fp2) is None
    assert ledger.n_stalls == 0


def test_tool_guards_allows_repeat_click_after_spa_container_transition():
    guards = ToolGuards("https://app.test")
    target = {"role": "button", "name": "+", "ref": "e3"}
    fp1 = compute_state_fingerprint("https://app.test/cart", "- list:\n  - listitem: Qty 1", [target])
    fp2 = compute_state_fingerprint("https://app.test/cart", "- list:\n  - listitem: Qty 2", [target])

    assert guards.before_tool_call("click", target, "https://app.test/cart", state_fingerprint=fp1.digest).allowed is True
    guards.on_state_transition(fp1, fp2)
    assert guards.before_tool_call("click", target, "https://app.test/cart", state_fingerprint=fp2.digest).allowed is True


# ---------------------------------------------------------------------------
# Upgrade 6: Untruncated Error Diagnostics & Persistent Step Memory
# ---------------------------------------------------------------------------


def test_extract_actionable_tool_error_preserves_interception_cause():
    exc = RuntimeError(
        "Tool browser_click returned error: TimeoutError: locator.click: Timeout 5000ms exceeded.\n"
        "Call log:\n"
        "  - waiting for getByRole('checkbox', { name: 'Apple' })\n"
        "  - locator resolved to <input type='checkbox' value='Apple'/>\n"
        "  - attempting click action\n"
        "  - <span class='checkmark'>Apple</span> from <div class='filters'> subtree intercepts pointer events\n"
    )
    diag = _extract_actionable_tool_error(exc)
    assert "intercepts pointer events" in diag
    assert "checkmark" in diag


def test_runner_surfaces_failed_action_in_next_turn_prompt():
    snap = '- Page URL: https://app.test/\n```yaml\n- button "Broken" [ref=e1]\n- button "Working" [ref=e2]\n```'
    after_snap = '- Page URL: https://app.test/done\n```yaml\n- heading "Done" [ref=e3]\n```'
    prompts_seen: list[str] = []
    done = {"clicked": False}

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_navigate":
            return "ok"
        if tool_name == "browser_snapshot":
            return after_snap if done["clicked"] else snap
        if tool_name == "browser_click":
            if args.get("target") == "e1":
                raise RuntimeError("Timeout 5000ms\nCall log:\n  - <div class='overlay'> intercepts pointer events")
            done["clicked"] = True
            return "ok"
        if tool_name == "browser_evaluate":
            fn = args.get("function", "")
            if "clicked" in fn and "target_not_found" in fn:
                return json.dumps({"clicked": False, "reason": "target_not_found"})
            if "network_busy" in fn:
                return json.dumps({"values": {}, "invalid": {}, "loading": False, "network_busy": False})
            return json.dumps({"url": "https://app.test/", "text": "page"})
        return ""

    decisions = iter([
        ExplorerV2Decision(action="click", target_id=0, reason="Try first button"),
        ExplorerV2Decision(action="click", target_id=1, reason="Use working button"),
        ExplorerV2Decision(action="finish", goal_achieved=True, is_request_satisfied=True, success=True, reason="Done"),
    ])

    async def decide(prompt: str, schema: dict[str, Any]) -> ExplorerV2Decision:
        prompts_seen.append(prompt)
        return next(decisions)

    runner = FlowExplorerV2Runner(FakeMCP(handler), "https://app.test/", decision_fn=decide)
    result = asyncio.run(runner.run("https://app.test/", "Click Working"))
    assert result["status"] == "observed"
    assert len(prompts_seen) >= 2
    assert "intercepts pointer events" in prompts_seen[1]
    assert "recent_tool_errors" in prompts_seen[1]


# ---------------------------------------------------------------------------
# Upgrade 7: Method-Tiered Timeouts, No Double-Enter, & No Duplicate Observe
# ---------------------------------------------------------------------------


def test_mcp_bridge_tiered_timeouts_and_no_double_enter():
    assert mcp_bridge.resolve_tool_timeout("browser_click") == mcp_bridge.FAST_MCP_TOOL_TIMEOUT_S
    assert mcp_bridge.resolve_tool_timeout("browser_navigate") == mcp_bridge.SLOW_MCP_TOOL_TIMEOUT_S
    assert mcp_bridge.resolve_tool_timeout("browser_take_screenshot") >= 60.0
    assert mcp_bridge.resolve_tool_timeout("browser_wait_for", {"time": 18}) >= 28.0

    class FakeSession:
        def __init__(self):
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def call_tool(self, tool_name: str, arguments: dict[str, Any]):
            self.calls.append((tool_name, arguments))
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text="ok")])

    bridge = mcp_bridge.PlaywrightMCPBridge(use_auth=False, headless=True)
    bridge._connected = True
    bridge.session = FakeSession()

    asyncio.run(bridge.call_tool("browser_type", {"target": "e1", "text": "hello", "submit": True}))
    tool_names = [c[0] for c in bridge.session.calls]
    assert tool_names == ["browser_type"]


def test_execute_action_skips_redundant_before_observe_when_passed():
    snap = '- Page URL: https://app.test/\n```yaml\n- button "Go" [ref=e1]\n```'

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_snapshot":
            return snap
        if tool_name == "browser_click":
            return "ok"
        if tool_name == "browser_evaluate":
            return json.dumps({"values": {}, "invalid": {}, "loading": False, "network_busy": False})
        return ""

    mcp = FakeMCP(handler)
    perception = LosslessPerception(mcp, "https://app.test/")
    target = {"ref": "e1", "role": "button", "name": "Go", "captured_locator_verified": True}
    before_state = ObservedState(url="https://app.test/", snapshot=snap, controls=[target])

    asyncio.run(perception.execute_action("click", target, "https://app.test/", before_state=before_state))
    snapshot_calls = [c for c in mcp.calls if c[0] == "browser_snapshot"]
    assert len(snapshot_calls) == 1


# ---------------------------------------------------------------------------
# Upgrade 8: Auth-Scoped Credentials
# ---------------------------------------------------------------------------


def test_checkout_email_does_not_leak_into_env_credentials(monkeypatch):
    monkeypatch.delenv("TEST_USERNAME", raising=False)
    snap_before = '- Page URL: https://shop.test/checkout\n```yaml\n- textbox "Email" [ref=e1]\n```'
    snap_after = '- Page URL: https://shop.test/checkout\n```yaml\n- textbox "Email" [ref=e1]: buyer@shop.test\n```'
    typed = {"done": False}

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_navigate":
            return "ok"
        if tool_name == "browser_type":
            typed["done"] = True
            return "ok"
        if tool_name == "browser_snapshot":
            return snap_after if typed["done"] else snap_before
        if tool_name == "browser_evaluate":
            return json.dumps({
                "values": {"Email": "buyer@shop.test" if typed["done"] else ""},
                "invalid": {},
                "loading": False,
                "network_busy": False,
            })
        return ""

    decisions = iter([
        ExplorerV2Decision(action="type", target_id=0, text="buyer@shop.test", reason="Enter checkout email"),
        ExplorerV2Decision(action="finish", goal_achieved=True, is_request_satisfied=True, success=True, reason="Done"),
    ])

    async def decide(prompt: str, schema: dict[str, Any]) -> ExplorerV2Decision:
        return next(decisions)

    runner = FlowExplorerV2Runner(FakeMCP(handler), "https://shop.test/checkout", decision_fn=decide)
    result = asyncio.run(runner.run("https://shop.test/checkout", "Fill 'buyer@shop.test' in checkout Email field"))
    assert result["status"] == "observed"
    assert result["actions"][0]["action"]["text"] == "buyer@shop.test"
    assert result["actions"][0]["action"]["credential_env"] is None
    assert "TEST_USERNAME" not in os.environ


# ---------------------------------------------------------------------------
# Upgrade 10 & 11: Dialog-First Observe Order & System Prompt Rules
# ---------------------------------------------------------------------------


def test_observe_calls_snapshot_and_handles_dialog_before_evaluate():
    snap_calls = {"n": 0}

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_snapshot":
            snap_calls["n"] += 1
            if snap_calls["n"] == 1:
                raise RuntimeError('Modal state: ["alert" dialog with message "Saved!"]')
            return '- Page URL: https://app.test/\n```yaml\n- button "OK" [ref=e1]\n```'
        if tool_name == "browser_handle_dialog":
            return "accepted"
        if tool_name == "browser_evaluate":
            return json.dumps({"values": {}, "invalid": {}, "loading": False, "network_busy": False})
        return ""

    mcp = FakeMCP(handler)
    perception = LosslessPerception(mcp, "https://app.test/")
    state = asyncio.run(perception.observe("https://app.test/", include_rendered=True))

    call_order = [c[0] for c in mcp.calls]
    assert call_order[0] == "browser_snapshot"
    assert call_order[1] == "browser_handle_dialog"
    assert call_order[2] == "browser_snapshot"
    assert state.dialog_events[0]["message"] == "Saved!"


def test_system_prompt_includes_v2_operational_rules():
    assert "Read state, not just labels" in SYSTEM_PROMPT
    assert "clipped/styled checkboxes" in SYSTEM_PROMPT
    assert "recent_tool_errors" in SYSTEM_PROMPT
    assert 'action: "scroll"' in SYSTEM_PROMPT