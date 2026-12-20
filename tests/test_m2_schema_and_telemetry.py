"""Milestone 2 acceptance tests: shared TraceStep/ControlSnapshot contracts, ARIA/portal telemetry, and header propagation."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from agents.explorer_v2.dom_probes import DOM_PROBE_JS
from agents.explorer_v2.ledger import MilestoneTracker, StateFingerprint, decompose_workflow_milestones
from agents.explorer_v2.perception import INTERACTIVE_ROLES, LosslessPerception
from agents.flow_explorer import FlowExplorer
from agents.mcp_bridge import PlaywrightMCPBridge
from engine.playwright_runner import execute_suite
from schemas import ControlSnapshot, WorkflowActionObservation
from schemas.test_plan_ir import ALLOWED_TRACE_KEYS, TraceStep
from utils.ir_compiler import compile_trace_to_test_plan_ir
from utils.trace_synthesis import compact_workflow_trace


def test_allowed_trace_keys_covers_all_compact_workflow_trace_keys_zero_drift():
    """ALLOWED_TRACE_KEYS and TraceStep must cover every key emitted by compact_workflow_trace with zero drift."""
    required_m2_keys = {
        "step_index",
        "sequence",
        "network_fatal_errors",
        "network_warnings",
        "same_origin_mutations",
        "portal_containers",
    }
    assert required_m2_keys <= ALLOWED_TRACE_KEYS
    assert required_m2_keys <= set(TraceStep.model_fields.keys())

    observations = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": {
                    "action": "type",
                    "target_id": 0,
                    "text": "Northstar",
                    "reason": "Filter by vendor",
                },
                "target": {"role": "textbox", "name": "Vendor", "ref": "e1"},
                "before_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - textbox "Vendor" [ref=e1]\n  - button "Filter" [ref=e2]',
                "after_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - textbox "Vendor" [ref=e1]\n  - button "Filter" [ref=e2]',
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "observed_at": "2026-12-19T00:00:00Z",
                "before_rendered": json.dumps({"text": "Vendor Filter", "controls": []}),
                "after_rendered": json.dumps({"text": "Vendor Filter", "controls": []}),
                "before_input_values": {"Vendor": ""},
                "after_input_values": {"Vendor": "Northstar"},
                "observed_wait_ms": 120,
                "transient_mutations": [{"kind": "status", "role": "status", "text": "Filtered"}],
                "network_fatal_errors": [],
                "network_warnings": [{"url": "https://app.example.test/api/warn", "status": 400}],
                "same_origin_mutations": [{"method": "POST", "url": "https://app.example.test/api/filter", "status": 200}],
                "portal_containers": [{"role": "listbox", "name": "Status Options", "trigger_name": "Status", "item_count": 2, "sample_items": ["Pending", "Approved"]}],
            },
            {
                "sequence": 1,
                "action": {
                    "action": "select",
                    "target_id": 1,
                    "option_value": "approved",
                    "reason": "Select approved status",
                },
                "target": {"role": "combobox", "name": "Status", "ref": "e3"},
                "before_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - combobox "Status" [ref=e3]\n  - button "Confirm" [ref=e4]',
                "after_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - combobox "Status" [ref=e3]\n  - button "Confirm" [ref=e4]',
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "observed_at": "2026-12-19T00:00:01Z",
                "before_control_states": [
                    {"key": "status", "tag": "select", "role": "combobox", "accessible_name": "Status", "dom_value": "pending", "selected_label": "Pending"}
                ],
                "after_control_states": [
                    {"key": "status", "tag": "select", "role": "combobox", "accessible_name": "Status", "dom_value": "approved", "selected_label": "Approved"}
                ],
            },
            {
                "sequence": 2,
                "action": {
                    "action": "handle_dialog",
                    "dialog_action": "accept",
                    "reason": "Accept confirmation dialog",
                },
                "target": {"role": "document", "name": "https://app.example.test/invoices"},
                "before_snapshot": "Page URL: https://app.example.test/invoices",
                "after_snapshot": "Page URL: https://app.example.test/invoices",
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "observed_at": "2026-12-19T00:00:02Z",
                "dialog_events": [{"dialog_type": "confirm", "message": "Proceed?", "handled": True, "action": "accept"}],
            },
            {
                "sequence": 3,
                "action": {
                    "action": "reload",
                    "reason": "Verify persistence across reload",
                },
                "target": {"role": "document", "name": "https://app.example.test/invoices"},
                "before_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - heading "Invoices" [ref=e5]',
                "after_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - heading "Invoices" [ref=e5]',
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "observed_at": "2026-12-19T00:00:03Z",
            },
        ],
    }

    compact = compact_workflow_trace(observations)
    assert len(compact["actions"]) == 4
    for idx, step in enumerate(compact["actions"]):
        unknown = set(step.keys()) - ALLOWED_TRACE_KEYS
        assert not unknown, f"Keys emitted by compact_workflow_trace missing from ALLOWED_TRACE_KEYS: {unknown}"
        assert step["step_index"] == idx
        assert step["sequence"] == idx
        TraceStep.model_validate(step)

    assert compact["actions"][0]["network_warnings"]
    assert compact["actions"][0]["same_origin_mutations"]
    assert compact["actions"][0]["portal_containers"]

    plan = compile_trace_to_test_plan_ir(
        module_name="invoices",
        class_name="InvoicesPage",
        test_title="Filter and approve invoices",
        compact_trace=compact,
        base_url="https://app.example.test/invoices",
    )
    assert [s.step_index for s in plan.methods[0].steps] == [0, 1, 2]


def test_control_snapshot_and_observation_strict_extended_aria_fields():
    """ControlSnapshot and WorkflowActionObservation validate all new ARIA/portal fields under extra='forbid', strict=True."""
    snap = ControlSnapshot(
        key="status_combo",
        tag="div",
        role="combobox",
        accessible_name="Status",
        dom_value="pending",
        aria_checked="mixed",
        aria_selected="true",
        aria_expanded="false",
        aria_pressed="true",
        aria_invalid="false",
        aria_valuetext="50 percent",
        contenteditable=True,
        portal_trigger_key="Status",
        portal_role="listbox",
    )
    assert snap.aria_checked == "mixed"
    assert snap.aria_selected == "true"
    assert snap.aria_expanded == "false"
    assert snap.aria_pressed == "true"
    assert snap.aria_invalid == "false"
    assert snap.aria_valuetext == "50 percent"
    assert snap.contenteditable is True
    assert snap.portal_trigger_key == "Status"
    assert snap.portal_role == "listbox"

    # Legacy minimal payload still validates with safe defaults
    minimal = ControlSnapshot(key="k1", tag="input", role="textbox")
    assert minimal.contenteditable is False
    assert minimal.portal_role is None

    # strict=True and extra="forbid" must reject unknown keys and coerced non-bool contenteditable
    with pytest.raises(ValidationError):
        ControlSnapshot(key="k1", tag="div", role="combobox", unknown_field="nope")
    with pytest.raises(ValidationError):
        ControlSnapshot(key="k1", tag="div", role="textbox", contenteditable="true")

    obs = WorkflowActionObservation.model_validate({
        "sequence": 0,
        "action": {"action": "click", "target_id": 0, "reason": "Open portal"},
        "target": {"role": "combobox", "name": "Status"},
        "before_snapshot": "Page URL: https://app.example.test/",
        "after_snapshot": "Page URL: https://app.example.test/",
        "before_url": "https://app.example.test/",
        "after_url": "https://app.example.test/",
        "observed_at": "2026-12-19T00:00:00Z",
        "portal_containers": [{"role": "listbox", "name": "Status Options", "item_count": 2, "sample_items": ["Open", "Closed"]}],
    })
    assert obs.portal_containers[0]["role"] == "listbox"
    with pytest.raises(ValidationError):
        WorkflowActionObservation.model_validate({
            "sequence": 0,
            "action": {"action": "click", "target_id": 0, "reason": "Open portal"},
            "target": {"role": "combobox", "name": "Status"},
            "before_snapshot": "",
            "after_snapshot": "",
            "before_url": "https://app.example.test/",
            "after_url": "https://app.example.test/",
            "observed_at": "2026-12-19T00:00:00Z",
            "unexpected_top_key": 123,
        })


def test_dom_probe_perception_and_ledger_custom_aria_and_portal_forwarding():
    """DOM_PROBE_JS, LosslessPerception, and MilestoneTracker handle extended ARIA widgets, portals, and loading settle."""
    for token in (
        '[role="combobox"]',
        '[role="listbox"]',
        '[role="option"]',
        '[role="switch"]',
        '[role="checkbox"]',
        '[role="radio"]',
        '[role="tab"]',
        '[role="slider"]',
        '[role="spinbutton"]',
        '[contenteditable="true"]',
        "aria-controls",
        "aria-owns",
        "aria-busy",
        "progressbar",
    ):
        assert token in DOM_PROBE_JS, f"Missing {token!r} in DOM_PROBE_JS"
    assert "waitForTimeout" not in DOM_PROBE_JS
    assert {"combobox", "listbox", "option", "switch", "checkbox", "radio", "tab", "slider", "spinbutton"} <= INTERACTIVE_ROLES

    probe_payload = {
        "values": {"Status": "Approved"},
        "invalid": {},
        "loading": False,
        "network_busy": False,
        "pending_requests": 0,
        "page_info": {"scrollY": 0},
        "select_options": {},
        "transient_events": [],
        "portal_containers": [
            {
                "role": "listbox",
                "name": "Status Menu",
                "trigger_name": "Status",
                "item_count": 2,
                "sample_items": ["Pending", "Approved"],
            }
        ],
        "control_states": [
            {
                "key": "opt_approved",
                "tag": "div",
                "input_type": "",
                "role": "option",
                "accessible_name": "Approved",
                "dom_value": "approved",
                "selected_label": "Approved",
                "checked": None,
                "disabled": False,
                "visible": True,
                "container_role": "listbox",
                "container_name": "Status Menu",
                "role_index": 1,
                "aria_checked": "false",
                "aria_selected": "true",
                "aria_expanded": "",
                "aria_pressed": "false",
                "aria_invalid": "false",
                "aria_valuetext": "Approved status",
                "contenteditable": False,
                "portal_trigger_key": "Status",
                "portal_role": "listbox",
            }
        ],
    }

    class _FakeMCP:
        async def call_tool(self, name: str, args: dict):
            if name == "browser_snapshot":
                return (
                    "Page URL: https://app.example.test/items\n"
                    '- combobox "Status" [ref=e1]\n'
                    '- listbox "Status Menu" [ref=e2]\n'
                    '  - option "Approved" [ref=e3]'
                )
            if name == "browser_evaluate":
                fn = str(args.get("function") or "")
                if "controlStates" in fn:
                    return f"### Result\n{json.dumps(probe_payload)}"
                return json.dumps({"url": "https://app.example.test/items", "text": "Approved"})
            return ""

    perception = LosslessPerception(_FakeMCP(), "https://app.example.test/items")
    state = asyncio.run(perception.observe("https://app.example.test/items", include_rendered=True))
    assert len(state.portal_containers) == 1
    assert state.portal_containers[0]["role"] == "listbox"
    assert len(state.control_states) == 1
    cs_item = state.control_states[0]
    validated = ControlSnapshot.model_validate(cs_item)
    assert validated.aria_selected == "true"
    assert validated.aria_valuetext == "Approved status"
    assert validated.portal_trigger_key == "Status"
    assert validated.portal_role == "listbox"

    # Ledger recognizes custom ARIA option/listbox filter actions
    tracker = MilestoneTracker(decompose_workflow_milestones("Filter items by selecting Approved."))
    assert [m.kind for m in tracker.milestones] == ["filter"]
    fp0 = StateFingerprint(url="https://app.example.test/items", ax_structure_hash="a0", control_states_hash="c0", modal_state_hash="", container_state_hash="k0", digest="d0")
    fp1 = StateFingerprint(url="https://app.example.test/items", ax_structure_hash="a1", control_states_hash="c1", modal_state_hash="", container_state_hash="k0", digest="d1")
    sat = tracker.evaluate_post_action(
        action="click",
        target={"role": "option", "name": "Approved"},
        before_url="https://app.example.test/items",
        after_url="https://app.example.test/items",
        before_snapshot='- listbox "Status"\n  - option "Pending"\n  - option "Approved"',
        after_snapshot='- row "INV-102 Approved"',
        before_controls=[],
        after_controls=[],
        before_fp=fp0,
        after_fp=fp1,
    )
    assert sat == ["M1"]


def test_extra_http_headers_propagation_across_explorer_mcp_and_runner(tmp_path: Path, monkeypatch):
    """FlowExplorer, PlaywrightMCPBridge, and execute_suite propagate extra_http_headers cleanly and reject header injection."""
    from schemas import TestExecutionResultsModel

    headers = {"X-Audit-Run": "l25-cert", "X-Tenant": "qa"}

    explorer = FlowExplorer(base_url="https://app.example.test", use_auth=False, extra_http_headers=headers)
    assert explorer.extra_http_headers == headers

    bridge = PlaywrightMCPBridge(base_url="https://app.example.test", use_auth=False, extra_http_headers=headers)
    bridge._connected = True
    mock_call = AsyncMock(return_value="ok")
    monkeypatch.setattr(bridge, "call_tool", mock_call)
    applied = asyncio.run(bridge.apply_extra_http_headers())
    assert applied is True
    mock_call.assert_awaited_once()
    tool_name, tool_args = mock_call.call_args.args
    assert tool_name == "browser_run_code_unsafe"
    assert "setExtraHTTPHeaders" in tool_args["code"]
    assert "l25-cert" in tool_args["code"]

    with pytest.raises(ValueError):
        asyncio.run(bridge.apply_extra_http_headers({"X-Bad": "val\r\nInjected: 1"}))

    spec_file = tmp_path / "sample.spec.ts"
    spec_file.write_text('import { test, expect } from "@playwright/test";\n', encoding="utf-8")
    captured_envs: list[dict[str, str]] = []

    async def _fake_run_managed(cmd, env=None, timeout=240):
        captured_envs.append(dict(env or {}))
        return 0, ""

    monkeypatch.setattr("engine.playwright_runner.inspect_assertions", lambda _txt: {"quality_passed": True})
    monkeypatch.setattr("engine.playwright_runner.inspect_source_closure", lambda _p: {})
    monkeypatch.setattr("engine.playwright_runner.run_managed", _fake_run_managed)
    monkeypatch.setattr(
        "engine.playwright_runner.read_execution_results",
        lambda report, spec, run_id, exit_code: TestExecutionResultsModel(
            run_id=run_id, passed=True, exit_code=0, test_count=1, assertions_executed=1
        ),
    )

    res = asyncio.run(
        execute_suite(
            specs={"home": spec_file},
            suite="core",
            run_id="a" * 32,
            run_dir=tmp_path,
            base_url="https://app.example.test",
            use_auth=False,
            headless=True,
            extra_http_headers=headers,
        )
    )
    assert res["home"].passed is True
    assert len(captured_envs) == 1
    assert json.loads(captured_envs[0]["EXTRA_HTTP_HEADERS"]) == headers
    assert captured_envs[0]["PLAYWRIGHT_BASE_URL"] == "https://app.example.test"

    with pytest.raises(ValueError):
        asyncio.run(
            execute_suite(
                specs={"home": spec_file},
                suite="core",
                run_id="a" * 32,
                run_dir=tmp_path,
                base_url="https://app.example.test",
                use_auth=False,
                headless=True,
                extra_http_headers={"X-Bad": 123},  # type: ignore[dict-item]
            )
        )


def test_storage_state_preserves_session_cookies_and_guards_clean_reset(tmp_path: Path):
    """When storage_state_path is set, emitter omits clearCookies/storage wipe; when None, reset is env-guarded; both pass AST validation."""
    import subprocess
    from main_v5 import PipelineOrchestratorV5
    from schemas.test_plan_ir import (
        ActionKind,
        ActionRole,
        ActionStepIR,
        AssertionIR,
        AssertionKind,
        LocatorChainIR,
        MatchMode,
        PomMethodIR,
        ProvenanceTag,
        SpecCallIR,
        TestPlanIR,
    )
    from utils.ir_compiler import emit_test_plan_to_files

    repo_root = Path(__file__).resolve().parents[1]

    def _make_plan(storage_state_path: str | None) -> TestPlanIR:
        return TestPlanIR(
            module_name="dashboard",
            pom_class_name="DashboardPage",
            pom_instance_name="dashboardPage",
            test_title="View dashboard",
            base_url_fallback="/dashboard",
            storage_state_path=storage_state_path,
            locators=[
                LocatorChainIR(property_name="refreshBtn", role="button", value="Refresh", match_mode=MatchMode.EXACT),
                LocatorChainIR(property_name="readyText", match_mode=MatchMode.TEXT_EXACT, value="Dashboard Ready"),
            ],
            methods=[
                PomMethodIR(
                    method_name="executeWorkflow",
                    steps=[
                        ActionStepIR(
                            kind=ActionKind.CLICK,
                            target_property="refreshBtn",
                            action_role=ActionRole.BUSINESS_MUTATION,
                        )
                    ],
                )
            ],
            spec_flow=[
                SpecCallIR(step_type="goto", url_path="/dashboard"),
                SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
                SpecCallIR(
                    step_type="assertion",
                    assertion=AssertionIR(
                        obligation_id="O1",
                        provenance=ProvenanceTag.OBSERVED_OUTCOME,
                        description="Verify dashboard ready",
                        kind=AssertionKind.TO_BE_VISIBLE,
                        target_property="readyText",
                    ),
                ),
            ],
        )

    def _assert_ast_valid(pom_p: Path, spec_p: Path) -> None:
        res = subprocess.run(
            ["node", str(repo_root / "validators" / "ast_validator.js"), str(pom_p), str(spec_p)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"ast_validator.js failed:\n{res.stdout}\n{res.stderr}"

    # 1. storage_state_path="auth.json" -> emits test.use({ storageState: ... }), NO clearCookies / localStorage.clear
    auth_dir = tmp_path / "with_auth"
    auth_pom = auth_dir / "pages" / "DashboardPage.ts"
    auth_spec = auth_dir / "tests" / "dashboard.spec.ts"
    emit_test_plan_to_files(_make_plan("auth.json"), str(auth_pom), str(auth_spec))
    auth_spec_txt = auth_spec.read_text(encoding="utf-8")
    assert "test.use({ storageState:" in auth_spec_txt
    assert "clearCookies(" not in auth_spec_txt
    assert "localStorage.clear" not in auth_spec_txt
    assert "sessionStorage.clear" not in auth_spec_txt
    _assert_ast_valid(auth_pom, auth_spec)

    # 2. storage_state_path=None -> guarded clearCookies & addInitScript
    noauth_dir = tmp_path / "no_auth"
    noauth_pom = noauth_dir / "pages" / "DashboardPage.ts"
    noauth_spec = noauth_dir / "tests" / "dashboard.spec.ts"
    emit_test_plan_to_files(_make_plan(None), str(noauth_pom), str(noauth_spec))
    noauth_spec_txt = noauth_spec.read_text(encoding="utf-8")
    assert "test.use({ storageState:" not in noauth_spec_txt
    assert "if (!process.env.PLAYWRIGHT_STORAGE_STATE && !process.env.AUTH_STATE_PATH)" in noauth_spec_txt
    assert "addInitScript" in noauth_spec_txt
    assert "clearCookies" in noauth_spec_txt
    _assert_ast_valid(noauth_pom, noauth_spec)

    # 3. PipelineOrchestratorV5._generation_scenario wires storage_state_path only when use_auth=True
    auth_json = tmp_path / "auth.json"
    auth_json.write_text(json.dumps({"cookies": [{"name": "sid", "value": "abc"}], "origins": []}), encoding="utf-8")
    dummy_contract = type(
        "DummyContract",
        (),
        {
            "stable_locators": [],
            "moderate_locators": [],
            "steps": [],
            "full_ax_snapshot": "",
            "multi_state_snapshots": {},
            "dom_observation": {},
            "api_fixtures": [],
            "precondition_actions": [],
            "prerequisite_actions": [],
            "active_modal_detected": False,
        },
    )()

    orch_auth = PipelineOrchestratorV5(
        prd_path=None,
        base_url="https://app.example.test",
        workflow="View dashboard",
        use_auth=True,
        storage_state_path=auth_json,
    )
    scen_auth = orch_auth._generation_scenario(dummy_contract, "dashboard", [])
    assert scen_auth["storage_state_path"] == str(auth_json.resolve())

    orch_noauth = PipelineOrchestratorV5(
        prd_path=None,
        base_url="https://app.example.test",
        workflow="View dashboard",
        use_auth=False,
    )
    scen_noauth = orch_noauth._generation_scenario(dummy_contract, "dashboard", [])
    assert scen_noauth["storage_state_path"] is None
