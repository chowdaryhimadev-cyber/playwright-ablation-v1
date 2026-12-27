"""Milestone 3A verification suite: Idiomatic Playwright emitter + network_status, Step Cache, and MCP Server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agents.explorer_v2.tao_runner import TAOAction, TAODeciderContext, TAORunner
from mcp_server import handle_jsonrpc_message
from tests.test_v4_tao_e2e import (
    REPO_ROOT,
    _StatefulSQLiteApp,
    _build_e2e_contract,
    _chromium_page,
    _scripted_e2e_decider,
)
from utils.v4_contract_compiler import audit_v4_contract_coverage
from utils.v4_idiomatic_emitter import emit_and_validate_v4_idiomatic
from utils.v4_step_cache import load_step_cache, replay_cached_contract
from validators.standalone_ablation_gate import run_standalone_ablation_gate


# ======================================================================
# 1. Idiomatic Playwright Emitter + Real `waitForResponse` (201) + Ablation
# ======================================================================


@pytest.mark.asyncio
async def test_v4_idiomatic_emitter_and_network_status_assertion(tmp_path: Path):
    app = _StatefulSQLiteApp(tmp_path / "idiomatic_e2e.db")
    try:
        contract = _build_e2e_contract(f"{app.base_url}/login")
        env_vals = {
            "TEST_PASSWORD": "ValidPass123!",
            "TEST_INVALID_PASSWORD": "WrongPassword999!",
        }

        runner = TAORunner(decider=_scripted_e2e_decider, env_values=env_vals, quiet_ms=150)
        async with _chromium_page() as page:
            trace = await runner.run(page, contract)
        assert trace.all_passed is True, f"TAO failed: {trace.failure_reason}"

        out_dir = REPO_ROOT / "qa-artifacts" / f"_pytest_v4_m3_idiomatic_{app.port}" / "output"
        spec_path, ast_report = emit_and_validate_v4_idiomatic(trace, out_dir)
        assert ast_report["passed"] is True, f"Idiomatic AST validation failed: {ast_report}"

        spec_code = spec_path.read_text(encoding="utf-8")
        # Verify idiomatic test.step structure and ZERO opaque executeSubGoal boilerplate
        assert "await test.step(" in spec_code
        assert "executeSubGoal" not in spec_code
        assert "page.waitForResponse(" in spec_code
        assert ".status()).toBe(201)" in spec_code
        # Verify zero duplicate heading assertion (PC-3 uses waitForResponse 201, PC-4 uses heading toContainText)
        assert spec_code.count("toContainText(uniqueSlugVal)") == 1
        assert 'page.getByRole("alert")' in spec_code
        assert "nth-of-type" not in spec_code
        assert "ValidPass123!" not in spec_code
        assert "WrongPassword999!" not in spec_code

        audit = audit_v4_contract_coverage(trace.contract, None, spec_code, baseline_contract=contract)
        assert audit["passed"] is True, f"Contract audit failed: {audit}"
        assert audit["required_total"] == 6
        assert len(audit["covered_ids"]) == 6

        # Reset DB once post-TAO, then run Live Playwright Run 1 & Run 2 back-to-back WITHOUT DB wipe
        app.reset_db()
        pw_env = os.environ.copy()
        pw_env.pop("ABLATION_RUN_ID", None)
        pw_env.update(env_vals)
        pw_env["PLAYWRIGHT_BASE_URL"] = app.base_url
        pw_env["BASE_URL"] = app.base_url
        pw_env["QA_WORKSPACE_OUTPUT"] = str(out_dir)
        pw_env["NO_AUTH"] = "1"
        pw_env["USE_AUTH"] = "0"
        npx_bin = "npx.cmd" if os.name == "nt" else "npx"

        run1 = subprocess.run(
            [npx_bin, "playwright", "test", spec_path.name, "--reporter=line"],
            cwd=str(REPO_ROOT),
            env=pw_env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert run1.returncode == 0, f"Idiomatic Run 1 failed:\n{run1.stdout}\n{run1.stderr}"

        run2 = subprocess.run(
            [npx_bin, "playwright", "test", spec_path.name, "--reporter=line"],
            cwd=str(REPO_ROOT),
            env=pw_env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert run2.returncode == 0, f"Idiomatic Run 2 failed:\n{run2.stdout}\n{run2.stderr}"

        rows = app.query_projects()
        assert len(rows) == 2
        assert len({r[1] for r in rows}) == 2
        assert all(r[2] == "Closed" for r in rows)

        # Verify idiomatic spec against real frozen playwright-ablation-gate --per-action
        ablation = run_standalone_ablation_gate(
            spec_path,
            per_action=True,
            max_mutations=12,
            env_extra=env_vals,
            base_url=app.base_url,
            use_auth=False,
            timeout_seconds=240,
        )
        assert ablation["ast_passed"] is True
        assert ablation["ast_violations"] == []
        assert ablation["verdict"] == "KILLED", f"Expected KILLED, got {ablation}"
        assert ablation["post_hardening_score"] == 1.0
        assert ablation["survived_count"] == 0
        assert ablation["infra_count"] == 0
    finally:
        app.close()


# ======================================================================
# 2. Intent Step Cache: Zero-LLM Replay + Targeted Single-SubGoal UI-Refactor Heal
# ======================================================================


@pytest.mark.asyncio
async def test_v4_step_cache_zero_llm_replay_and_targeted_cache_miss_heal(tmp_path: Path):
    app = _StatefulSQLiteApp(tmp_path / "cache_test.db")
    try:
        contract = _build_e2e_contract(f"{app.base_url}/login")
        cache_path = tmp_path / ".qa-cache" / f"{contract.contract_id}.cache.json"
        env_vals = {
            "TEST_PASSWORD": "ValidPass123!",
            "TEST_INVALID_PASSWORD": "WrongPassword999!",
        }

        # Run 1 (Cold): populates .qa-cache/<contract_id>.cache.json
        async with _chromium_page() as page:
            res1 = await replay_cached_contract(
                page,
                contract,
                cache_path,
                _scripted_e2e_decider,
                env_values=env_vals,
                quiet_ms=120,
            )
        assert res1.trace.all_passed is True
        assert cache_path.is_file()
        assert res1.cache_hits == 0
        assert res1.llm_calls > 0
        total_steps = len(res1.trace.steps)
        assert total_steps == 12

        # Run 2 (Warm Hit): fallback_decider MUST NOT be called (0 LLM calls!)
        def _forbidden_decider(_ctx: TAODeciderContext) -> TAOAction:
            raise AssertionError("Fallback decider must not be invoked on a clean cache hit!")

        async with _chromium_page() as page:
            res2 = await replay_cached_contract(
                page,
                contract,
                cache_path,
                _forbidden_decider,
                env_values=env_vals,
                quiet_ms=120,
            )
        assert res2.trace.all_passed is True
        assert res2.cache_hits == total_steps
        assert res2.cache_misses == 0
        assert res2.llm_calls == 0
        assert res2.healed_steps == 0

        # Run 3 (Simulated UI Refactor): rename "Close item" -> "Archive & Close" ONLY in SG-4!
        def _refactor_heal_decider(ctx: TAODeciderContext) -> TAOAction:
            assert ctx.subgoal.id == "SG-4", f"Only SG-4 should miss cache; got {ctx.subgoal.id}"
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if ctx.step_in_subgoal == 0:
                return TAOAction(action="click", node_id=by_name["Archive & Close"].node_id)
            status_el = next(el for el in ctx.snapshot.elements if el.role == "status" and "Closed" in el.name)
            return TAOAction(action="subgoal_done", evidence_node_ids=[status_el.node_id], reasoning="Healed close button")

        async with _chromium_page() as page:
            # Intercept project detail HTML to simulate renamed button ("Close item" -> "Archive & Close")
            async def _rewrite_close_label(route):
                resp = await route.fetch()
                body = (await resp.text()).replace(">Close item<", ">Archive & Close<")
                await route.fulfill(response=resp, body=body)

            await page.route("**/projects/*", _rewrite_close_label)
            res3 = await replay_cached_contract(
                page,
                contract,
                cache_path,
                _refactor_heal_decider,
                env_values=env_vals,
                quiet_ms=120,
            )

        assert res3.trace.all_passed is True, f"Targeted cache-miss heal failed: {res3.trace.failure_reason}"
        assert res3.cache_misses == 1
        assert res3.healed_steps == 1
        assert res3.cache_hits == total_steps - 1
        assert res3.llm_calls == 2  # 1 click + 1 subgoal_done strictly inside SG-4!

        # Verify cache file was updated with the new locator AND immutable postconditions stayed intact
        updated_cache = load_step_cache(cache_path)
        assert updated_cache is not None
        sg4_entries = [e for e in updated_cache.steps if e.subgoal_id == "SG-4"]
        assert len(sg4_entries) == 1
        assert "Archive & Close" in (sg4_entries[0].resolved_locator or "")
        contract.enforce_immutable_postconditions(res3.trace.contract)
    finally:
        app.close()


# ======================================================================
# 3. MCP Server Tool Contracts (Initialize, List, Plan, Ablation Gate, Stdio)
# ======================================================================


def test_v4_mcp_server_tool_contracts(tmp_path: Path):
    # 1. Protocol initialize + tools/list
    init_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "playwright-ablation-v4"

    list_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert list_resp is not None
    tool_names = [t["name"] for t in list_resp["result"]["tools"]]
    assert tool_names == ["plan_contract", "run_v4_tao", "verify_ablation_gate"]

    # 2. tools/call -> plan_contract
    sample = _build_e2e_contract("http://127.0.0.1:9999/login")
    plan_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "plan_contract",
                "arguments": {
                    "raw_goal": sample.raw_goal,
                    "start_url": sample.start_url,
                },
            },
        },
        planner_llm=lambda _p: json.dumps(sample.to_yaml_dict()),
    )
    assert plan_resp is not None
    assert plan_resp["result"]["isError"] is False
    plan_payload = json.loads(plan_resp["result"]["content"][0]["text"])
    assert plan_payload["contract_id"] == sample.contract_id
    assert "SG-1" in plan_payload["contract_yaml"]

    # 3. tools/call -> verify_ablation_gate (fast real AST + runtime gate on a tiny synthetic spec)
    tiny_out = REPO_ROOT / "qa-artifacts" / "_pytest_v4_mcp_gate" / "output"
    tiny_tests = tiny_out / "tests"
    tiny_tests.mkdir(parents=True, exist_ok=True)
    tiny_spec = tiny_tests / "mcp_smoke.spec.ts"
    tiny_spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('mcp smoke', async ({ page }) => {\n"
        "  await page.setContent('<button onclick=\"this.textContent=\\'Done\\'\">Go</button>');\n"
        "  await page.getByRole('button', { name: 'Go', exact: true }).click();\n"
        "  await expect(page.getByRole('button', { name: 'Done', exact: true })).toContainText('Done');\n"
        "});\n",
        encoding="utf-8",
    )
    gate_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "verify_ablation_gate",
                "arguments": {
                    "spec_path": str(tiny_spec),
                    "base_url": "http://127.0.0.1:1",
                    "max_mutations": 2,
                },
            },
        }
    )
    assert gate_resp is not None
    assert gate_resp["result"]["isError"] is False
    gate_payload = json.loads(gate_resp["result"]["content"][0]["text"])
    assert gate_payload["ast_passed"] is True
    assert gate_payload["verdict"] == "KILLED"
    assert gate_payload["mutation_score"] == 1.0

    # 4. Real stdio subprocess framing check (`python mcp_server.py`)
    stdio_in = (
        json.dumps({"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}})
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "mcp_server.py")],
        cwd=str(REPO_ROOT),
        input=stdio_in,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"mcp_server.py stdio failed: {proc.stderr}"
    resp_lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert len(resp_lines) == 2
    assert resp_lines[0]["id"] == 10
    assert [t["name"] for t in resp_lines[1]["result"]["tools"]] == [
        "plan_contract",
        "run_v4_tao",
        "verify_ablation_gate",
    ]


# ======================================================================
# 4. Epistemic Planner Route Sanitization + url_matches Binding Invariants
# ======================================================================


@pytest.mark.asyncio
async def test_v4_epistemic_url_matches_binding_and_planner_sanitization():
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import XRaySnapshot
    from agents.planner_v4 import plan_contract_from_goal
    from schemas.execution_plan import Postcondition

    # Planner must strip fabricated unseen paths not mentioned in raw_goal, while preserving explicit ones
    hallucinated_plan = {
        "contract_id": "CT-EPISTEMIC-01",
        "title": "Login transition",
        "start_url": "http://127.0.0.1:8000/login",
        "raw_goal": "Sign in and confirm the landing page loads, then visit /checkout.",
        "subgoals": [
            {
                "id": "SG-1",
                "order": 1,
                "kind": "auth",
                "intent": "Sign in",
                "inputs": {"password": "${ENV:TEST_PASSWORD}"},
                "postconditions": [
                    {
                        "id": "PC-1",
                        "kind": "url_matches",
                        "description": "Navigated away from login",
                        "expected_signals": ["/fabricated-home", "loaded"],
                        "required": True,
                        "immutable": True,
                    },
                    {
                        "id": "PC-2",
                        "kind": "url_matches",
                        "description": "Reached explicit checkout route",
                        "expected_signals": ["/checkout"],
                        "required": True,
                        "immutable": True,
                    },
                ],
            }
        ],
    }
    planned = plan_contract_from_goal(
        hallucinated_plan["raw_goal"],
        hallucinated_plan["start_url"],
        llm_callable=lambda _p: json.dumps(hallucinated_plan),
    )
    assert planned.subgoals[0].postconditions[0].expected_signals == []
    assert planned.subgoals[0].postconditions[1].expected_signals == ["/checkout"]

    # (a) Empty or semantic expected_signals passes when /login redirects to /
    pc_semantic = Postcondition(
        id="PC-1",
        kind="url_matches",
        description="Redirected away from login",
        expected_signals=["loaded"],
    )
    snap_root = XRaySnapshot(url="http://127.0.0.1:8000/", title="App", viewport=(1280, 720), elements=[])
    ev_ok = await _bind_postcondition_evidence(
        None, pc_semantic, snap_root, [], [], {}, subgoal_start_url="http://127.0.0.1:8000/login"
    )
    assert ev_ok is not None
    assert ev_ok["url_path"] == "/"

    # (b) Fails closed when stuck on /login
    snap_stuck = XRaySnapshot(url="http://127.0.0.1:8000/login", title="Sign In", viewport=(1280, 720), elements=[])
    ev_stuck = await _bind_postcondition_evidence(
        None, pc_semantic, snap_stuck, [], [], {}, subgoal_start_url="http://127.0.0.1:8000/login"
    )
    assert ev_stuck is None

    # (c) Explicit path signal ["/checkout"] still fails closed when landing on /cart
    pc_explicit = Postcondition(
        id="PC-2",
        kind="url_matches",
        description="Reached checkout",
        expected_signals=["/checkout"],
    )
    snap_cart = XRaySnapshot(url="http://127.0.0.1:8000/cart", title="Cart", viewport=(1280, 720), elements=[])
    ev_wrong = await _bind_postcondition_evidence(
        None, pc_explicit, snap_cart, [], [], {}, subgoal_start_url="http://127.0.0.1:8000/items"
    )
    assert ev_wrong is None


# ======================================================================
# 5. Forensic Flight Recorder (`v4_trace.json`) Persistence & Secret Redaction
# ======================================================================


@pytest.mark.asyncio
async def test_v4_flight_recorder_writes_trace_on_failure_and_redacts_secrets(tmp_path: Path):
    from utils.v4_contract_compiler import run_v4_pipeline

    app = _StatefulSQLiteApp(tmp_path / "flight_rec.db")
    secret_pw = "UltraSecretPass_98765!"
    try:
        contract = _build_e2e_contract(f"{app.base_url}/login")
        contract_file = tmp_path / "flight_contract.yaml"
        contract_file.write_text(contract.to_yaml_str(), encoding="utf-8")

        # Deterministic failing decider: fills password with secret then repeatedly claims subgoal_done
        # without clicking Sign In, forcing postcondition_missing + turn budget exhaustion.
        def _failing_decider(ctx: TAODeciderContext) -> TAOAction:
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if ctx.step_in_subgoal == 0 and "Password" in by_name:
                return TAOAction(
                    action="fill",
                    node_id=by_name["Password"].node_id,
                    value="${ENV:TEST_PASSWORD}",
                )
            return TAOAction(
                action="subgoal_done",
                evidence_node_ids=[],
                reasoning="Attempting premature finish",
            )

        out_root = tmp_path / "v4_run_out"
        exit_code, summary = await run_v4_pipeline(
            contract_path=contract_file,
            output_root=out_root,
            decider=_failing_decider,
            env_values={"TEST_PASSWORD": secret_pw, "TEST_INVALID_PASSWORD": "BadPass_98765!"},
        )
        assert exit_code == 2
        assert summary["tao_all_passed"] is False
        assert summary["planned_subgoals_count"] == 5
        assert summary["recoverable_errors_count"] >= 1

        trace_file = Path(summary["trace_path"])
        assert trace_file.is_file()
        raw_trace_text = trace_file.read_text(encoding="utf-8")
        assert secret_pw not in raw_trace_text
        assert "BadPass_98765!" not in raw_trace_text

        trace_doc = json.loads(raw_trace_text)
        assert trace_doc["contract_id"] == contract.contract_id
        assert trace_doc["tao_all_passed"] is False
        assert len(trace_doc["planned_contract"]["subgoals"]) == 5
        assert len(trace_doc["subgoal_outcomes"]) == 1
        assert trace_doc["subgoal_outcomes"][0]["id"] == "SG-1"
        assert trace_doc["subgoal_outcomes"][0]["status"] == "failed"
        assert len(trace_doc["turn_records"]) >= 2
        assert trace_doc["turn_records"][0]["outcome"] == "ok"
        assert any(r["outcome"] == "postcondition_missing" for r in trace_doc["turn_records"])
        assert any("PC-1" in (r.get("error_detail") or "") for r in trace_doc["turn_records"])
    finally:
        app.close()


# ======================================================================
# 6. v4.1 Universal Fixes: Text Landmarks, Initial-Load url_matches, Snake-Case Sanitization
# ======================================================================


@pytest.mark.asyncio
async def test_v4_xray_captures_non_heading_titles_and_flash_banners_with_semantic_locators():
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, resolve_xray_locator

    html = """<!DOCTYPE html>
    <html>
    <head><title>Non-Heading Content Fixture</title></head>
    <body style="padding:24px;font-family:sans-serif;">
      <header>
        <span class="title" data-test="page-title">Order Information</span>
      </header>
      <main>
        <div class="flash-error">Invalid password provided</div>
        <button>Continue</button>
      </main>
    </body>
    </html>"""
    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)
        by_name = {el.name: el for el in snap.elements}

        assert "Order Information" in by_name
        title_el = by_name["Order Information"]
        assert title_el.role == "text"
        assert not title_el.states.get("editable")
        _, title_spec = await resolve_xray_locator(page, title_el)
        assert title_spec == 'text="Order Information"'

        assert "Invalid password provided" in by_name
        flash_el = by_name["Invalid password provided"]
        assert flash_el.role == "text"
        _, flash_spec = await resolve_xray_locator(page, flash_el)
        assert flash_spec == 'text="Invalid password provided"'


@pytest.mark.asyncio
async def test_v4_initial_load_navigate_url_matches_and_synthetic_signal_sanitization():
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import XRayElement, XRaySnapshot
    from agents.planner_v4 import plan_contract_from_goal
    from schemas.execution_plan import Postcondition

    # 1. Synthetic snake_case and colon-code signals stripped by _sanitize_planned_payload
    synthetic_plan = {
        "contract_id": "CT-SYNTH-01",
        "title": "Sanitize synthetic signals",
        "start_url": "http://127.0.0.1:8000/",
        "raw_goal": "Log in with invalid password and confirm error banner appears.",
        "subgoals": [
            {
                "id": "SG-1",
                "order": 1,
                "kind": "act",
                "intent": "Submit invalid login",
                "inputs": {"password": "${ENV:TEST_INVALID_PASSWORD}"},
                "postconditions": [
                    {
                        "id": "PC-1",
                        "kind": "error_displayed",
                        "description": "Error banner appears",
                        "expected_signals": ["login_error_visible", "cart-badge:1", "invalid"],
                        "required": True,
                        "immutable": True,
                    }
                ],
            }
        ],
    }
    planned = plan_contract_from_goal(
        synthetic_plan["raw_goal"],
        synthetic_plan["start_url"],
        llm_callable=lambda _p: json.dumps(synthetic_plan),
    )
    assert planned.subgoals[0].postconditions[0].expected_signals == ["invalid"]

    # 2. SG-1 (kind="navigate", steps_recorded=0) succeeds when start_url auto-redirected to /_/#/login
    pc_nav = Postcondition(id="PC-1", kind="url_matches", description="On login page", expected_signals=[])
    snap_login = XRaySnapshot(
        url="http://127.0.0.1:8090/_/#/login",
        title="Login",
        viewport=(1280, 720),
        elements=[
            XRayElement(
                node_id="x1",
                role="button",
                name="Login",
                tag="button",
                zone="main",
                bbox=(10, 10, 80, 30),
            )
        ],
    )
    ev_nav = await _bind_postcondition_evidence(
        None,
        pc_nav,
        snap_login,
        [],
        [],
        {},
        subgoal_start_url="http://127.0.0.1:8090/_/#/login",
        subgoal_kind="navigate",
        steps_recorded=0,
        initial_requested_url="http://127.0.0.1:8090/_/",
    )
    assert ev_nav is not None
    assert ev_nav["url"] == "http://127.0.0.1:8090/_/#/login"

    # 3. An auth sub-goal that stays stuck on /_/#/login MUST still fail closed!
    ev_stuck_auth = await _bind_postcondition_evidence(
        None,
        pc_nav,
        snap_login,
        [],
        [],
        {},
        subgoal_start_url="http://127.0.0.1:8090/_/#/login",
        subgoal_kind="auth",
        steps_recorded=3,
        initial_requested_url="http://127.0.0.1:8090/_/",
    )
    assert ev_stuck_auth is None


# ======================================================================
# 7. v4.2 Universal Fixes: Below-Fold Visibility + scroll, Explicit value="", 2-Step Cycle Breaker
# ======================================================================


@pytest.mark.asyncio
async def test_v4_below_fold_button_captured_and_clicked_plus_scroll_action():
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, format_for_llm, resolve_xray_locator

    tall_html = """<!DOCTYPE html>
    <html><head><title>Tall Form</title></head>
    <body style="margin:0;padding:16px;height:1600px;">
      <main>
        <h1>Long Application Form</h1>
        <div style="height:1050px;"></div>
        <button id="below-submit" onclick="document.getElementById('out').textContent='Submitted'">Submit Order</button>
        <div id="out" role="status">Pending</div>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(tall_html)
        snap = await capture_xray_snapshot(page)
        assert snap.scroll_height >= 1500
        assert snap.offscreen_count >= 1
        by_name = {el.name: el for el in snap.elements}
        assert "Submit Order" in by_name
        submit_el = by_name["Submit Order"]
        assert submit_el.offscreen == "below"

        rendered = format_for_llm(snap)
        assert 'offscreen="below"' in rendered
        assert "scroll=0/" in rendered

        # Direct auto-scrolled click works cleanly in live Chromium
        loc, _ = await resolve_xray_locator(page, submit_el)
        await loc.click()
        assert await page.text_content("#out") == "Submitted"

        # Open modal still blocks background below-the-fold elements
        modal_html = """<!DOCTYPE html>
        <html><head><title>Modal Block</title></head>
        <body style="margin:0;padding:16px;height:1600px;">
          <main>
            <div style="height:1050px;"></div>
            <button id="bg-below">Hidden Behind Modal</button>
          </main>
          <dialog open style="position:fixed;top:100px;left:100px;">
            <button>Modal OK</button>
          </dialog>
        </body></html>"""
        await page.set_content(modal_html)
        await page.evaluate("() => window.scrollTo(0, 0)")
        snap_modal = await capture_xray_snapshot(page)
        modal_names = {el.name for el in snap_modal.elements}
        assert "Modal OK" in modal_names
        assert "Hidden Behind Modal" not in modal_names


@pytest.mark.asyncio
async def test_v4_empty_input_value_explicit_and_password_empty_vs_filled():
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, format_for_llm

    html = """<!DOCTYPE html>
    <html><head><title>Input States</title></head>
    <body style="padding:24px;">
      <main>
        <label for="u1">Empty User</label><input id="u1" type="text" value="" />
        <label for="u2">Filled User</label><input id="u2" type="text" value="abc" />
        <label for="p1">Empty Pass</label><input id="p1" type="password" value="" />
        <label for="p2">Filled Pass</label><input id="p2" type="password" value="TopSecret!" />
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)
        by_name = {el.name: el for el in snap.elements}

        assert by_name["Empty User"].states.get("current_value") == ""
        assert by_name["Filled User"].states.get("current_value") == "abc"
        assert by_name["Empty Pass"].states.get("current_value") == ""
        assert by_name["Filled Pass"].states.get("current_value") == "[REDACTED]"

        rendered = format_for_llm(snap)
        assert '"Empty User" {editable=true, value=""}' in rendered
        assert '"Filled User" {editable=true, value="abc"}' in rendered
        assert '"Empty Pass" {editable=true, value=""}' in rendered
        assert '"Filled Pass" {editable=true, value="[REDACTED]"}' in rendered
        assert "TopSecret!" not in rendered


@pytest.mark.asyncio
async def test_v4_two_step_cycle_breaker_and_same_form_empty_input_hint(tmp_path: Path):
    from schemas.execution_plan import Postcondition, SubGoal, TestContract

    app = _StatefulSQLiteApp(tmp_path / "cycle_test.db")
    try:
        contract = TestContract(
            contract_id="CT-CYCLE-01",
            title="Detect 2-step fill+click cycle and empty username hint",
            start_url=f"{app.base_url}/login",
            raw_goal="Sign in to dashboard.",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="auth",
                    intent="Sign in with valid credentials",
                    inputs={"username": "operator", "password": "${ENV:TEST_PASSWORD}"},
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="url_matches",
                            description="Redirected to dashboard",
                            expected_signals=[],
                            required=True,
                            immutable=True,
                        )
                    ],
                    max_actions=8,
                )
            ],
        ).validate_contract()

        seen_hints: list[str] = []

        def _cycling_decider(ctx: TAODeciderContext) -> TAOAction:
            if ctx.recoverable_feedback:
                seen_hints.append(ctx.recoverable_feedback)
            by_name = {el.name: el for el in ctx.snapshot.elements}
            # Repeatedly execute 2-step cycle: fill(Password) -> click(Sign In) without filling Username
            if ctx.step_in_subgoal % 2 == 0:
                return TAOAction(action="fill", node_id=by_name["Password"].node_id, value="${ENV:TEST_PASSWORD}")
            return TAOAction(action="click", node_id=by_name["Sign In"].node_id)

        runner = TAORunner(decider=_cycling_decider, env_values={"TEST_PASSWORD": "ValidPass123!"}, quiet_ms=100)
        async with _chromium_page() as page:
            trace = await runner.run(page, contract)

        assert trace.all_passed is False
        assert trace.loop_breaker_triggered is True
        assert trace.subgoal_statuses["SG-1"] == "stalled"
        assert any('Username' in h and 'value=""' in h for h in seen_hints)
        assert any("2-step cycle" in e for e in trace.recoverable_errors)
    finally:
        app.close()


@pytest.mark.asyncio
async def test_v4_table_cells_captured_and_asserted_semantically():
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, format_for_llm, resolve_xray_locator
    from schemas.execution_plan import Postcondition
    from utils.v4_idiomatic_emitter import _ts_locator_expr

    html = """<!DOCTYPE html>
    <html><head><title>Inventory Grid</title></head>
    <body style="padding:24px;">
      <main>
        <h1>Records</h1>
        <table>
          <thead>
            <tr><th>Owner</th><th>Status</th><th>Actions</th></tr>
          </thead>
          <tbody>
            <tr>
              <td>Alice Rivera</td>
              <td>Confirmed</td>
              <td><button type="button">Edit</button> <button type="button">Delete</button></td>
            </tr>
            <tr>
              <td></td>
              <td>Pending</td>
              <td><a href="#row2">Inspect</a></td>
            </tr>
          </tbody>
        </table>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)

        cell_nodes = [el for el in snap.elements if el.role == "cell"]
        header_nodes = [el for el in snap.elements if el.role == "columnheader"]
        cell_names = [el.name for el in cell_nodes]
        header_names = [el.name for el in header_nodes]

        assert "Owner" in header_names
        assert "Status" in header_names
        assert "Alice Rivera" in cell_names
        assert "Confirmed" in cell_names
        assert "Pending" in cell_names
        # Button-only and link-only cells must NOT be duplicated as text cells
        assert "Edit Delete" not in cell_names
        assert "Inspect" not in cell_names

        alice_el = next(el for el in cell_nodes if el.name == "Alice Rivera")
        loc, spec = await resolve_xray_locator(page, alice_el)
        assert await loc.count() == 1
        assert spec in ('role=cell[name="Alice Rivera"]', 'text="Alice Rivera"')
        ts_expr = _ts_locator_expr(spec)
        assert "getByRole(\"cell\"" in ts_expr or "getByText(\"Alice Rivera\"" in ts_expr

        pc_text = Postcondition(
            id="PC-1",
            kind="text_visible",
            description="Record owner appears in table",
            expected_signals=["Alice Rivera"],
            required=True,
            immutable=True,
        )
        ev = await _bind_postcondition_evidence(page, pc_text, snap, [alice_el.node_id], [], {})
        assert ev is not None
        assert ev["role"] == "cell"
        assert ev["observed_text"] == "Alice Rivera"
        assert "Alice Rivera" in format_for_llm(snap)


@pytest.mark.asyncio
async def test_v4_select_options_exposed_and_normalized_recovery(tmp_path: Path):
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, format_for_llm
    from schemas.execution_plan import Postcondition, SubGoal, TestContract

    html = """<!DOCTYPE html>
    <html><head><title>Booking Form</title></head>
    <body style="padding:24px;">
      <main>
        <h1>Schedule</h1>
        <label for="branch">Branch</label>
        <select id="branch" name="branch">
          <option value="east">Eastwood Clinic</option>
          <option value="north">Northwing Center</option>
          <option value="south">Southbay Annex</option>
        </select>
        <div id="chosen" role="status">Eastwood Clinic</div>
        <script>
          document.getElementById('branch').addEventListener('change', (e) => {
            const sel = e.target;
            document.getElementById('chosen').textContent = sel.options[sel.selectedIndex].text;
          });
        </script>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)
        sel_el = next(el for el in snap.elements if el.role == "combobox")
        assert sel_el.states.get("options") == ["Eastwood Clinic", "Northwing Center", "Southbay Annex"]
        rendered = format_for_llm(snap)
        assert 'options=["Eastwood Clinic", "Northwing Center", "Southbay Annex"]' in rendered

    # Test both nonexistent option (recoverable_error, zero crash) and whitespace-normalized match
    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        contract = TestContract(
            contract_id="CT-SELECT-01",
            title="Select option recovery",
            start_url=f"http://127.0.0.1:{port}/",
            raw_goal="Select North Wing Center.",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="act",
                    intent="Select North Wing Center from dropdown",
                    inputs={"branch": "North Wing Center"},
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="Selected branch displayed",
                            expected_signals=["Northwing Center"],
                            required=True,
                            immutable=True,
                        )
                    ],
                    max_actions=6,
                )
            ],
        ).validate_contract()

        turn_num = {"n": 0}
        seen_feedback: list[str] = []

        def _decider(ctx: TAODeciderContext) -> TAOAction:
            turn_num["n"] += 1
            if ctx.recoverable_feedback:
                seen_feedback.append(ctx.recoverable_feedback)
            sel = next(el for el in ctx.snapshot.elements if el.role == "combobox")
            if turn_num["n"] == 1:
                # Completely nonexistent option -> must return clean recoverable_error listing options
                return TAOAction(action="select", node_id=sel.node_id, value="Nonexistent Office")
            if turn_num["n"] == 2:
                # Whitespace difference ("North Wing Center" vs "Northwing Center") -> normalized recovery
                return TAOAction(action="select", node_id=sel.node_id, value="North Wing Center")
            status_el = next(el for el in ctx.snapshot.elements if el.role == "status")
            return TAOAction(action="subgoal_done", evidence_node_ids=[status_el.node_id], reasoning="Selected")

        import shutil
        import uuid

        out_dir = REPO_ROOT / "qa-artifacts" / f"_pytest_select_{uuid.uuid4().hex[:8]}"
        contract_file = tmp_path / "select_contract.json"
        contract_file.write_text(json.dumps(contract.to_yaml_dict()), encoding="utf-8")

        from utils.v4_contract_compiler import run_v4_pipeline

        try:
            rc, summary = await run_v4_pipeline(
                contract_path=contract_file,
                decider=_decider,
                output_root=out_dir,
                run_id="select-test",
                emit_style="idiomatic",
                verify_ablation=False,
            )
            assert rc == 0, summary
            assert (out_dir / "v4_trace.json").is_file()
            assert any("Northwing Center" in fb for fb in seen_feedback)
            spec_text = Path(summary["spec_path"]).read_text(encoding="utf-8")
            # Generated spec must use the actual DOM label, not the mismatched whitespace string
            assert '.selectOption("Northwing Center")' in spec_text
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_v4_playwright_action_timeout_is_contained_as_recoverable_error(tmp_path: Path, monkeypatch):
    import agents.explorer_v2.tao_runner as tao_mod
    from schemas.execution_plan import Postcondition, SubGoal, TestContract
    from utils.v4_contract_compiler import run_v4_pipeline

    monkeypatch.setattr(tao_mod, "_DOM_ACTION_TIMEOUT_MS", 400)

    html = """<!DOCTYPE html>
    <html><head><title>Disabled Action</title></head>
    <body style="padding:24px;">
      <main>
        <button id="locked" disabled>Locked Action</button>
        <button id="unlock" type="button" onclick="document.getElementById('msg').textContent='Unlocked'">Unlock</button>
        <div id="msg" role="status">Waiting</div>
      </main>
    </body></html>"""

    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        contract = TestContract(
            contract_id="CT-TIMEOUT-01",
            title="Contained timeout recovery",
            start_url=f"http://127.0.0.1:{port}/",
            raw_goal="Unlock status.",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="act",
                    intent="Click unlock",
                    inputs={},
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="Unlocked status shown",
                            expected_signals=["Unlocked"],
                            required=True,
                            immutable=True,
                        )
                    ],
                    max_actions=4,
                )
            ],
        ).validate_contract()

        calls = {"n": 0}

        def _decider(ctx: TAODeciderContext) -> TAOAction:
            calls["n"] += 1
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if calls["n"] == 1:
                # Clicking a disabled button triggers Playwright TimeoutError -> must be caught, not crash!
                return TAOAction(action="click", node_id=by_name["Locked Action"].node_id)
            if calls["n"] == 2:
                return TAOAction(action="click", node_id=by_name["Unlock"].node_id)
            status_el = next(el for el in ctx.snapshot.elements if el.role == "status")
            return TAOAction(action="subgoal_done", evidence_node_ids=[status_el.node_id], reasoning="Recovered")

        import shutil
        import uuid

        out_dir = REPO_ROOT / "qa-artifacts" / f"_pytest_timeout_{uuid.uuid4().hex[:8]}"
        contract_file = tmp_path / "timeout_contract.json"
        contract_file.write_text(json.dumps(contract.to_yaml_dict()), encoding="utf-8")

        try:
            rc, summary = await run_v4_pipeline(
                contract_path=contract_file,
                decider=_decider,
                output_root=out_dir,
                run_id="timeout-test",
                emit_style="idiomatic",
                verify_ablation=False,
            )
            assert rc == 0, summary
            trace_path = out_dir / "v4_trace.json"
            assert trace_path.is_file()
            trace_data = json.loads(trace_path.read_text(encoding="utf-8"))
            assert any(tr["outcome"] == "recoverable_error" for tr in trace_data["turn_records"])
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_v4_semantic_locator_beats_data_test_and_passes_gate_rule2():
    import shutil
    import subprocess
    import uuid
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, resolve_xray_locator
    from utils.v4_idiomatic_emitter import _ts_locator_expr

    html = """<!DOCTYPE html>
    <html><head><title>Catalog Item</title></head>
    <body style="padding:24px;">
      <main>
        <a href="#item1" data-test="item-01ABC">Precision Wrench</a>
        <button type="button" data-test="add-item">Add to basket</button>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)
        by_name = {el.name: el for el in snap.elements}

        link_loc, link_spec = await resolve_xray_locator(page, by_name["Precision Wrench"])
        btn_loc, btn_spec = await resolve_xray_locator(page, by_name["Add to basket"])

        assert await link_loc.count() == 1
        assert await btn_loc.count() == 1
        assert link_spec == 'role=link[name="Precision Wrench"]'
        assert btn_spec == 'role=button[name="Add to basket"]'
        assert "data-test" not in link_spec
        assert "data-test" not in btn_spec

        ts_link = _ts_locator_expr(link_spec)
        ts_btn = _ts_locator_expr(btn_spec)
        assert ts_link == 'page.getByRole("link", { name: "Precision Wrench", exact: true })'
        assert ts_btn == 'page.getByRole("button", { name: "Add to basket", exact: true })'

    # Verify the emitted spec passes frozen standalone playwright-ablation-gate AST Rule 2 with 0 violations
    gate_cli = Path(r"D:\Downloads\playwright-ablation-gate\dist\cli.js")
    if gate_cli.is_file():
        tmp_dir = REPO_ROOT / "qa-artifacts" / f"_pytest_gate_rule2_{uuid.uuid4().hex[:8]}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            spec_file = tmp_dir / "semantic_only.spec.ts"
            spec_file.write_text(
                "import { test, expect } from '@playwright/test';\n"
                "test('semantic locators', async ({ page }) => {\n"
                "  await page.goto('/');\n"
                f"  await {ts_link}.click();\n"
                f"  await {ts_btn}.click();\n"
                f"  await expect({ts_btn}).toBeVisible();\n"
                "});\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                ["node", str(gate_cli), str(spec_file), "--ast-only", "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert proc.returncode == 0, f"Gate AST failed:\n{proc.stdout}\n{proc.stderr}"
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_v4_opacity_zero_checkboxes_captured_with_row_scoped_locator():
    from agents.explorer_v2.xray_observer import (
        capture_xray_snapshot,
        compute_xray_diff,
        resolve_xray_locator,
    )
    from utils.v4_idiomatic_emitter import _ts_locator_expr

    html = """<!DOCTYPE html>
    <html><head><title>Custom Checkboxes</title>
    <style>
      li { position: relative; list-style: none; height: 44px; padding-left: 48px; }
      input.custom-toggle { opacity: 0; position: absolute; left: 0; top: 0; width: 40px; height: 40px; margin: 0; }
    </style>
    </head>
    <body style="padding:24px;">
      <main>
        <ul>
          <li><input type="checkbox" class="custom-toggle" /><label>Alpha</label></li>
          <li><input type="checkbox" class="custom-toggle" /><label>Beta</label></li>
        </ul>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        before = await capture_xray_snapshot(page)
        checkboxes = [el for el in before.elements if el.role == "checkbox"]
        assert len(checkboxes) == 2
        alpha_cb = next(el for el in checkboxes if el.states.get("context") == "Alpha")
        assert alpha_cb.states.get("checked") is False

        loc, spec = await resolve_xray_locator(page, alpha_cb)
        assert await loc.count() == 1
        assert spec == 'role=listitem[filter="Alpha"]>>role=checkbox'
        assert _ts_locator_expr(spec) == 'page.getByRole("listitem").filter({ hasText: "Alpha" }).getByRole("checkbox")'

        await loc.click()
        after = await capture_xray_snapshot(page)
        diff = compute_xray_diff(before, after)
        assert diff.has_meaningful_delta is True
        alpha_after = next(el for el in after.elements if el.role == "checkbox" and el.states.get("context") == "Alpha")
        assert alpha_after.states.get("checked") is True


@pytest.mark.asyncio
async def test_v4_spinbutton_quantity_binds_to_have_value_not_price_cell():
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import capture_xray_snapshot
    from schemas.execution_plan import Postcondition
    from utils.v4_idiomatic_emitter import _build_dom_assertion_spec

    html = """<!DOCTYPE html>
    <html><head><title>Cart Table</title></head>
    <body style="padding:24px;">
      <main>
        <table>
          <tbody>
            <tr>
              <td>Widget</td>
              <td><input type="number" min="1" value="1" /></td>
              <td>$14.15</td>
            </tr>
          </tbody>
        </table>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)

        pc_qty = Postcondition(
            id="PC-QTY",
            kind="text_visible",
            description="The quantity for the product is shown as 1",
            expected_signals=["1"],
            required=True,
            immutable=True,
        )
        ev = await _bind_postcondition_evidence(page, pc_qty, snap, [], [], {})
        assert ev is not None
        assert ev["role"] == "spinbutton"
        assert ev.get("assertion_kind") == "value"
        assert ev.get("observed_value") == "1"
        assert "$14.15" not in str(ev.get("observed_text") or "")

        pc_qty.verified_evidence = ev
        _, stmt = _build_dom_assertion_spec(pc_qty, {})
        assert '.toHaveValue("1")' in stmt
        assert "$14.15" not in stmt


@pytest.mark.asyncio
async def test_v4_same_url_drawer_satisfies_open_view_without_route_change():
    from agents.planner_v4 import _sanitize_planned_payload
    from schemas.execution_plan import Postcondition, SubGoal, TestContract

    # 1. Verify _sanitize_planned_payload strips guessed non-URL keywords from url_matches
    raw_payload = {
        "contract_id": "CT-DRAWER-01",
        "title": "Open drawer",
        "subgoals": [
            {
                "id": "SG-1",
                "order": 1,
                "kind": "navigate",
                "intent": "Open the basket drawer",
                "inputs": {},
                "postconditions": [
                    {
                        "id": "PC-1",
                        "kind": "url_matches",
                        "description": "Basket view is open",
                        "expected_signals": ["cart", "/guessed-route"],
                        "required": True,
                        "immutable": True,
                    }
                ],
                "max_actions": 6,
            }
        ],
    }
    sanitized = _sanitize_planned_payload(
        raw_payload,
        raw_goal="Open the basket and proceed to checkout.",
        start_url="http://127.0.0.1:8000/",
        auth_profile=None,
        reset_state_cmd=None,
    )
    assert sanitized["subgoals"][0]["postconditions"][0]["expected_signals"] == []

    # 2. Local SPA where clicking "Basket" opens a same-URL drawer revealing heading + checkout button
    html = """<!DOCTYPE html>
    <html><head><title>Drawer SPA</title></head>
    <body style="padding:24px;">
      <header>
        <button id="open-drawer" type="button" onclick="document.getElementById('drawer').style.display='block'">Basket</button>
      </header>
      <main>
        <div id="drawer" style="display:none;">
          <h2>Selected Items</h2>
          <div>Item Alpha</div>
          <button type="button">Proceed to Checkout</button>
        </div>
      </main>
    </body></html>"""

    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        contract = TestContract(
            contract_id="CT-DRAWER-SPA",
            title="Same-URL drawer",
            start_url=f"http://127.0.0.1:{port}/",
            raw_goal="Open the basket.",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="navigate",
                    intent="Open the basket",
                    inputs={},
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="url_matches",
                            description="Basket view opens",
                            expected_signals=[],
                            required=True,
                            immutable=True,
                        )
                    ],
                    max_actions=4,
                )
            ],
        ).validate_contract()

        calls = {"n": 0}

        def _decider(ctx: TAODeciderContext) -> TAOAction:
            calls["n"] += 1
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if calls["n"] == 1:
                return TAOAction(action="click", node_id=by_name["Basket"].node_id)
            return TAOAction(
                action="subgoal_done",
                evidence_node_ids=[by_name["Selected Items"].node_id, by_name["Proceed to Checkout"].node_id],
                reasoning="Drawer opened",
            )

        runner = TAORunner(decider=_decider, quiet_ms=100)
        async with _chromium_page() as page:
            trace = await runner.run(page, contract)

        assert trace.all_passed is True
        ev = trace.contract.subgoals[0].postconditions[0].verified_evidence or {}
        assert ev.get("in_page_drawer_fallback") is True
        assert ev.get("observed_text") in ("Selected Items", "Proceed to Checkout")

        # 3. Verify an `auth` subgoal stuck on the same URL STILL fails closed even if DOM elements appear
        auth_contract = TestContract(
            contract_id="CT-AUTH-STRICT",
            title="Auth still strict",
            start_url=f"http://127.0.0.1:{port}/login",
            raw_goal="Sign in.",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="auth",
                    intent="Sign in",
                    inputs={},
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="url_matches",
                            description="Navigates away from login",
                            expected_signals=[],
                            required=True,
                            immutable=True,
                        )
                    ],
                    max_actions=2,
                )
            ],
        ).validate_contract()

        auth_calls = {"n": 0}

        def _auth_decider(ctx: TAODeciderContext) -> TAOAction:
            auth_calls["n"] += 1
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if auth_calls["n"] == 1:
                return TAOAction(action="click", node_id=by_name["Basket"].node_id)
            return TAOAction(action="subgoal_done", evidence_node_ids=[by_name["Selected Items"].node_id], reasoning="Done")

        runner_auth = TAORunner(decider=_auth_decider, quiet_ms=100)
        async with _chromium_page() as page:
            auth_trace = await runner_auth.run(page, auth_contract)
        assert auth_trace.all_passed is False
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_v4_strict_postcondition_rejects_unrelated_cross_binding():
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import capture_xray_snapshot
    from schemas.execution_plan import Postcondition

    html = """<!DOCTYPE html>
    <html><head><title>Submitted Results</title></head>
    <body style="padding:24px;">
      <main>
        <h1>Submission Summary</h1>
        <p id="u">alex_qa</p>
        <p id="c">Routine QA check</p>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)
        by_name = {el.name: el for el in snap.elements}
        cited = [by_name["alex_qa"].node_id, by_name["Routine QA check"].node_id]

        claimed: set[str] = set()
        pc_comment = Postcondition(
            id="PC-3",
            kind="text_visible",
            description="Submitted comment is visible",
            expected_signals=["Routine QA check"],
            required=True,
            immutable=True,
        )
        ev_comment = await _bind_postcondition_evidence(
            page, pc_comment, snap, cited, [], {}, claimed_node_ids=claimed
        )
        assert ev_comment is not None
        assert ev_comment["observed_text"] == "Routine QA check"
        claimed.add(ev_comment["node_id"])

        pc_missing_radio = Postcondition(
            id="PC-5",
            kind="text_visible",
            description="Option 1 selection is visible",
            expected_signals=["opt1"],
            required=True,
            immutable=True,
        )
        ev_missing = await _bind_postcondition_evidence(
            page, pc_missing_radio, snap, cited, [], {}, claimed_node_ids=claimed
        )
        # Must fail closed (None) instead of stealing "Routine QA check"
        assert ev_missing is None


@pytest.mark.asyncio
async def test_v4_adjacent_text_checkbox_radio_and_scoped_nth_locator():
    import shutil
    import subprocess
    import uuid
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, format_for_llm, resolve_xray_locator
    from utils.v4_idiomatic_emitter import _ts_locator_expr

    html = """<!DOCTYPE html>
    <html><head><title>Table Form Controls</title></head>
    <body style="padding:24px;">
      <main>
        <table>
          <tbody>
            <tr>
              <td>
                Check Options:<br/>
                <input type="checkbox" name="chk[]" value="optA" />Option A
                <input type="checkbox" name="chk[]" value="optB" />Option B
                <input type="checkbox" name="chk[]" value="optC" />Option C
              </td>
            </tr>
            <tr>
              <td>
                Radio Choices:<br/>
                <input type="radio" name="rad" value="r1" />Choice 1
                <input type="radio" name="rad" value="r2" />Choice 2
                <input type="radio" name="rad" value="r3" />Choice 3
              </td>
            </tr>
          </tbody>
        </table>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)
        cbs = [el for el in snap.elements if el.role == "checkbox"]
        rads = [el for el in snap.elements if el.role == "radio"]
        assert [el.states.get("context") for el in cbs] == ["Option A", "Option B", "Option C"]
        assert [el.states.get("context") for el in rads] == ["Choice 1", "Choice 2", "Choice 3"]

        rendered = format_for_llm(snap)
        assert 'context="Option A"' in rendered
        assert 'context="Choice 1"' in rendered

        cb_loc, cb_spec = await resolve_xray_locator(page, cbs[0])
        rad_loc, rad_spec = await resolve_xray_locator(page, rads[0])
        assert await cb_loc.count() == 1
        assert await rad_loc.count() == 1
        assert ">>nth=0" in cb_spec
        assert ">>nth=0" in rad_spec
        assert not cb_spec.startswith("css=")
        assert not rad_spec.startswith("css=")

        ts_cb = _ts_locator_expr(cb_spec)
        ts_rad = _ts_locator_expr(rad_spec)
        assert '.getByRole("checkbox").nth(0)' in ts_cb
        assert '.getByRole("radio").nth(0)' in ts_rad

        await cb_loc.click()
        await rad_loc.click()
        assert await cb_loc.is_checked() is True
        assert await rad_loc.is_checked() is True

    # Verify frozen standalone gate AST passes with 0 violations
    gate_cli = Path(r"D:\Downloads\playwright-ablation-gate\dist\cli.js")
    if gate_cli.is_file():
        tmp_dir = REPO_ROOT / "qa-artifacts" / f"_pytest_nth_gate_{uuid.uuid4().hex[:8]}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            spec_file = tmp_dir / "scoped_nth.spec.ts"
            spec_file.write_text(
                "import { test, expect } from '@playwright/test';\n"
                "test('scoped nth semantic locators', async ({ page }) => {\n"
                "  await page.goto('/');\n"
                f"  await {ts_cb}.click();\n"
                f"  await {ts_rad}.click();\n"
                f"  await expect({ts_cb}).toBeChecked();\n"
                "});\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                ["node", str(gate_cli), str(spec_file), "--ast-only", "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert proc.returncode == 0, f"Gate AST failed:\n{proc.stdout}\n{proc.stderr}"
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def test_v5_honesty_classifier_stops_on_app_bug_and_repairs_test_bug(tmp_path: Path):
    from utils.v4_repair_loop import run_v4_verify_and_repair_loop

    spec_file = tmp_path / "sample.spec.ts"
    orig_spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('sample flow', async ({ page }) => {\n"
        "  await page.goto('/');\n"
        "  await page.getByRole('button', { name: 'Save' }).click();\n"
        "  await expect(page.getByText('Saved')).toBeVisible();\n"
        "});\n"
    )
    spec_file.write_text(orig_spec, encoding="utf-8")

    # 1. APP_BUG (HTTP 500): must STOP immediately with 0 repair LLM calls and verdict="APP_BUG"
    llm_calls = {"n": 0}

    def _never_called_llm(_p: str) -> str:
        llm_calls["n"] += 1
        return json.dumps({"diagnosis": "should not run", "updated_spec": orig_spec})

    app_bug_res = run_v4_verify_and_repair_loop(
        spec_file,
        out_dir=tmp_path,
        origin_url="http://127.0.0.1:8000",
        use_auth=False,
        verify_ablation=False,
        max_mutations=4,
        reset_state_cmd=None,
        env_values={},
        max_repair_rounds=2,
        repair_llm_callable=_never_called_llm,
        playwright_runner=lambda _p: {
            "passed": False,
            "returncode": 1,
            "stdout": "Error: 500 Internal Server Error on POST /api/save",
            "stderr": "",
        },
    )
    assert app_bug_res["verdict"] == "APP_BUG"
    assert app_bug_res["repair_rounds_used"] == 0
    assert llm_calls["n"] == 0

    # 2. TEST_BUG (locator mismatch): must repair cleanly in 1 round and pass
    pw_calls = {"n": 0}
    fixed_spec = orig_spec.replace("name: 'Save'", "name: 'Save Changes'")

    def _pw_flaky_then_pass(p: Path) -> dict[str, Any]:
        pw_calls["n"] += 1
        if "Save Changes" in p.read_text(encoding="utf-8"):
            return {"passed": True, "returncode": 0, "stdout": "1 passed", "stderr": ""}
        return {"passed": False, "returncode": 1, "stdout": "Timeout waiting for button 'Save'", "stderr": ""}

    test_bug_res = run_v4_verify_and_repair_loop(
        spec_file,
        out_dir=tmp_path,
        origin_url="http://127.0.0.1:8000",
        use_auth=False,
        verify_ablation=False,
        max_mutations=4,
        reset_state_cmd=None,
        env_values={},
        max_repair_rounds=2,
        repair_llm_callable=lambda _p: json.dumps({"diagnosis": "Renamed button label", "updated_spec": fixed_spec}),
        playwright_runner=_pw_flaky_then_pass,
    )
    assert test_bug_res["verdict"] == "PASSED"
    assert test_bug_res["exit_code"] == 0
    assert test_bug_res["repair_rounds_used"] == 1
    assert "Save Changes" in spec_file.read_text(encoding="utf-8")


def test_v5_repair_guardrail_rejects_cheating_sleep_or_action_deletion(tmp_path: Path):
    from utils.v4_repair_loop import validate_repaired_spec_guardrails

    spec_file = tmp_path / "guard.spec.ts"
    orig_spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('guard flow', async ({ page }) => {\n"
        "  await page.goto('/');\n"
        "  await page.getByLabel('Name').fill('Alice');\n"
        "  await page.getByRole('button', { name: 'Submit' }).click();\n"
        "  await expect(page.getByText('Done')).toBeVisible();\n"
        "});\n"
    )
    spec_file.write_text(orig_spec, encoding="utf-8")

    # Cheating #1: adding waitForTimeout -> MUST BE REJECTED by single AST gate
    sleep_cheat = orig_spec.replace("await page.goto('/');", "await page.goto('/');\n  await page.waitForTimeout(2000);")
    ok_sleep, errs_sleep, _ = validate_repaired_spec_guardrails(
        orig_spec, sleep_cheat, spec_file, trigger="playwright_fail"
    )
    assert ok_sleep is False
    assert any("waitForTimeout" in e or "Rule 5" in e for e in errs_sleep)

    # Cheating #2: deleting a user action during ablation tightening -> MUST BE REJECTED
    delete_cheat = orig_spec.replace("  await page.getByLabel('Name').fill('Alice');\n", "")
    ok_del, errs_del, _ = validate_repaired_spec_guardrails(
        orig_spec, delete_cheat, spec_file, trigger="ablation_survived"
    )
    assert ok_del is False
    assert any("action count dropped" in e for e in errs_del)


@pytest.mark.asyncio
async def test_v5_aria_snapshot_captures_nested_text_and_aligns_get_by_role():
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, resolve_xray_locator

    html = """<!DOCTYPE html>
    <html><head><title>ARIA Native Perception</title></head>
    <body style="padding:24px;">
      <main>
        <div class="plain-wrapper">Welcome <strong>Jordan Vance</strong></div>
        <div class="card">
          <a href="#item-42"><img src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==" width="40" height="40" alt="" /></a>
          <a href="#item-42">Titanium Multitool</a>
        </div>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)

        assert snap.aria_snapshot
        names = [el.name for el in snap.elements]
        assert any("Jordan Vance" in n for n in names)
        assert any("Welcome Jordan Vance" in n for n in names)

        # Unnamed duplicate image-wrapper <a> must be skipped; only the named accessible link remains
        links = [el for el in snap.elements if el.role == "link"]
        assert len(links) == 1
        assert links[0].name == "Titanium Multitool"

        loc, spec = await resolve_xray_locator(page, links[0])
        assert await loc.count() == 1
        assert spec == 'role=link[name="Titanium Multitool"]'
        assert "nth-of-type" not in spec


@pytest.mark.asyncio
async def test_v5_som_vision_fallback_triggers_only_on_stall_not_normal_turns():
    from schemas.execution_plan import Postcondition, SubGoal, TestContract

    html = """<!DOCTYPE html>
    <html><head><title>Stall Recovery</title></head>
    <body style="padding:24px;">
      <main>
        <button id="noop" type="button">Noop</button>
        <button id="real" type="button" onclick="document.getElementById('out').textContent='Recovered OK'">Apply</button>
        <div id="out" role="status">Idle</div>
      </main>
    </body></html>"""

    import http.server
    import threading

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        contract = TestContract(
            contract_id="CT-SOM-01",
            title="SoM Vision Fallback",
            start_url=f"http://127.0.0.1:{port}/",
            raw_goal="Apply action.",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="act",
                    intent="Click Apply",
                    inputs={},
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="Recovered OK shown",
                            expected_signals=["Recovered OK"],
                            required=True,
                            immutable=True,
                        )
                    ],
                    max_actions=6,
                )
            ],
        ).validate_contract()

        # 1. Healthy run: 0 vision calls
        vision_healthy = {"n": 0}

        def _healthy_decider(ctx: TAODeciderContext) -> TAOAction:
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if ctx.step_in_subgoal == 0:
                return TAOAction(action="click", node_id=by_name["Apply"].node_id)
            return TAOAction(action="subgoal_done", evidence_node_ids=[by_name["Recovered OK"].node_id], reasoning="Done")

        def _count_vision(_p: str, _b64: str) -> str:
            vision_healthy["n"] += 1
            return json.dumps({"action": "press", "key": "Escape"})

        runner_ok = TAORunner(decider=_healthy_decider, vision_decider=_count_vision, quiet_ms=50)
        async with _chromium_page() as page:
            tr_ok = await runner_ok.run(page, contract)
        assert tr_ok.all_passed is True
        assert vision_healthy["n"] == 0
        assert tr_ok.vision_fallbacks_used == 0

        # 2. Stalled run (2 consecutive zero-delta clicks on Noop): triggers exactly 1 SoM vision call and recovers
        vision_stall = {"n": 0, "has_png": False}

        def _stalling_decider(ctx: TAODeciderContext) -> TAOAction:
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if "Recovered OK" in by_name:
                return TAOAction(action="subgoal_done", evidence_node_ids=[by_name["Recovered OK"].node_id], reasoning="Recovered")
            return TAOAction(action="click", node_id=by_name["Noop"].node_id)

        def _recovering_vision(prompt: str, img_b64: str) -> str:
            import re as _re

            vision_stall["n"] += 1
            vision_stall["has_png"] = len(img_b64) > 200
            # Parse node_id of "Apply" button from numbered elements in prompt
            m = _re.search(r'(x\d+)\s+\[button\]\s+"Apply"', prompt)
            assert m, f"Expected Apply button in vision prompt:\n{prompt}"
            return json.dumps({"action": "click", "node_id": m.group(1)})

        runner_stall = TAORunner(decider=_stalling_decider, vision_decider=_recovering_vision, quiet_ms=50)
        async with _chromium_page() as page:
            tr_stall = await runner_stall.run(page, contract)
            # Confirm overlay DOM node was cleaned up in finally
            overlay_present = await page.evaluate("() => Boolean(document.getElementById('__qa_som_overlay__'))")

        assert tr_stall.all_passed is True
        assert vision_stall["n"] == 1
        assert vision_stall["has_png"] is True
        assert tr_stall.vision_fallbacks_used == 1
        assert any(r.vision_fallback_used for r in tr_stall.turn_records)
        assert overlay_present is False
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_v521_generic_entity_postcondition_binding_and_402_token_parser():
    """Verify generic placeholder postconditions (e.g. signals=['product']) bind cited live item links + qty='1',
    and verify OpenRouter 402 affordable-token parsing."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from schemas.execution_plan import TestContract
    from utils.llm_client import _parse_affordable_tokens_from_402

    assert _parse_affordable_tokens_from_402(
        RuntimeError("Error code: 402 - You requested up to 65536 tokens, but can only afford 35234.")
    ) == 35234
    assert _parse_affordable_tokens_from_402(RuntimeError("Normal 500 error")) is None

    html = """<!doctype html><html><body>
      <main id="app">
        <div id="catalog">
          <h1>Catalog</h1>
          <a href="#item" id="item-link" onclick="showCart(); return false;">Ceramic Coffee Mug</a>
        </div>
        <div id="cart" style="display:none">
          <h1>Shopping Cart</h1>
          <table><tr>
            <td><a href="#item-detail">Ceramic Coffee Mug</a></td>
            <td><input type="text" aria-label="Quantity" value="1" /></td>
          </tr></table>
        </div>
      </main>
      <script>
        function showCart() {
          document.getElementById('catalog').style.display = 'none';
          document.getElementById('cart').style.display = 'block';
        }
      </script>
    </body></html>"""

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        contract = TestContract.from_dict(
            {
                "contract_id": "CT-V521-GENERIC",
                "title": "Generic entity cart check",
                "raw_goal": "Open a product and confirm the product appears in the cart with quantity 1.",
                "start_url": f"http://127.0.0.1:{port}/",
                "subgoals": [
                    {
                        "id": "SG-1",
                        "order": 1,
                        "kind": "act",
                        "intent": "Open a product into cart",
                        "inputs": {},
                        "postconditions": [
                            {
                                "id": "PC-1",
                                "kind": "text_visible",
                                "description": "Shopping Cart heading visible",
                                "expected_signals": ["Shopping Cart"],
                                "required": True,
                                "immutable": True,
                            }
                        ],
                        "max_actions": 4,
                    },
                    {
                        "id": "SG-2",
                        "order": 2,
                        "kind": "assert",
                        "intent": "Confirm the product appears in the cart with quantity 1",
                        "inputs": {},
                        "postconditions": [
                            {
                                "id": "PC-2",
                                "kind": "text_visible",
                                "description": "The product name is visible in the cart",
                                "expected_signals": ["product"],
                                "required": True,
                                "immutable": True,
                            },
                            {
                                "id": "PC-3",
                                "kind": "element_state",
                                "description": "Quantity input shows value 1",
                                "expected_signals": ["1"],
                                "required": True,
                                "immutable": True,
                            },
                        ],
                        "max_actions": 4,
                    },
                ],
            }
        )

        def _decider(ctx: TAODeciderContext) -> TAOAction:
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if ctx.subgoal.id == "SG-1":
                if "Shopping Cart" in by_name:
                    return TAOAction(action="subgoal_done", evidence_node_ids=[by_name["Shopping Cart"].node_id])
                return TAOAction(action="click", node_id=by_name["Ceramic Coffee Mug"].node_id)
            qty_node = next(el for el in ctx.snapshot.elements if el.role == "textbox")
            return TAOAction(
                action="subgoal_done",
                evidence_node_ids=[by_name["Ceramic Coffee Mug"].node_id, qty_node.node_id],
            )

        runner = TAORunner(decider=_decider, quiet_ms=50)
        async with _chromium_page() as page:
            tr = await runner.run(page, contract)

        assert tr.all_passed is True, f"Expected generic-entity cart binding to pass, got: {tr.failure_reason}"
        pc2 = tr.contract.subgoals[1].postconditions[0]
        pc3 = tr.contract.subgoals[1].postconditions[1]
        assert pc2.verified_evidence is not None
        assert pc2.verified_evidence["observed_text"] == "Ceramic Coffee Mug"
        assert pc3.verified_evidence is not None
        assert pc3.verified_evidence["observed_value"] == "1"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_v522_duplicate_aria_buttons_resolve_via_nth_and_separate_headings_from_links():
    """Verify duplicate same-name ARIA buttons resolve cleanly via `.nth(idx)` (and emit valid TS),
    and `format_for_llm` separates INTERACTIVE CONTROLS from VISIBLE TEXT & CONTENT."""
    from agents.explorer_v2.xray_observer import capture_xray_snapshot, format_for_llm, resolve_xray_locator
    from utils.v4_idiomatic_emitter import _ts_locator_expr

    html = """<!doctype html><html><body>
      <main>
        <div>
          <button type="button" id="tab-submit">Submit</button>
        </div>
        <form onsubmit="document.getElementById('msg').textContent='Form Submitted'; return false;">
          <h4><a href="#item">Widget Alpha</a></h4>
          <button type="submit" id="form-submit">Submit</button>
        </form>
        <p id="msg"></p>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)
        submit_btns = [el for el in snap.elements if el.role == "button" and el.name == "Submit"]
        assert len(submit_btns) == 2

        loc0, spec0 = await resolve_xray_locator(page, submit_btns[0])
        loc1, spec1 = await resolve_xray_locator(page, submit_btns[1])
        assert spec0 == 'role=button[name="Submit"]>>nth=0'
        assert spec1 == 'role=button[name="Submit"]>>nth=1'
        assert _ts_locator_expr(spec1) == 'page.getByRole("button", { name: "Submit", exact: true }).nth(1)'

        await loc1.click()
        assert await page.locator("#msg").text_content() == "Form Submitted"

        rendered = format_for_llm(snap)
        assert "INTERACTIVE CONTROLS (use for click/fill/select):" in rendered
        assert "VISIBLE TEXT & CONTENT (read-only evidence" in rendered
        idx_int = rendered.index("INTERACTIVE CONTROLS")
        idx_txt = rendered.index("VISIBLE TEXT & CONTENT")
        assert rendered.index('[link] "Widget Alpha"') > idx_int
        assert rendered.index('[link] "Widget Alpha"') < idx_txt
        assert rendered.index('[heading] "Widget Alpha"') > idx_txt


@pytest.mark.asyncio
async def test_v522_vision_handoff_injects_recovery_context_and_blocks_repeat_zero_delta(tmp_path):
    """Verify Vision recovery injects LAST_VISION_RECOVERY + blocked_actions into the next text turn,
    grants bonus budget, and verify pre-submit self-echo toHaveValue guardrail."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from schemas.execution_plan import TestContract
    from utils.v4_repair_loop import validate_repaired_spec_guardrails

    # 1. Verify pre-submit self-echo toHaveValue guardrail rejects tautology
    orig_spec = """import { test, expect } from '@playwright/test';
test('login', async ({ page }) => {
  await page.goto('/');
  await page.getByRole('textbox', { name: 'User', exact: true }).fill('alice');
  await page.getByRole('button', { name: 'Go', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Welcome', exact: true })).toBeVisible();
});
"""
    tautology_spec = """import { test, expect } from '@playwright/test';
test('login', async ({ page }) => {
  await page.goto('/');
  await page.getByRole('textbox', { name: 'User', exact: true }).fill('alice');
  await expect(page.getByRole('textbox', { name: 'User', exact: true })).toHaveValue('alice');
  await page.getByRole('button', { name: 'Go', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Welcome', exact: true })).toBeVisible();
});
"""
    ok_g, errs_g, _ = validate_repaired_spec_guardrails(
        orig_spec, tautology_spec, tmp_path / "login.spec.ts", trigger="ablation_survived"
    )
    assert ok_g is False
    assert any("pre-submit self-echo" in e for e in errs_g)

    # 2. Verify Vision handoff memory + blocked_actions in live Chromium TAO
    html = """<!doctype html><html><body>
      <main>
        <button id="noop" type="button">Noop</button>
        <button id="finish" type="button" onclick="document.getElementById('out').textContent='All Clear';">Finish</button>
        <div id="out" role="status"></div>
      </main>
    </body></html>"""

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        contract = TestContract.from_dict(
            {
                "contract_id": "CT-V522-HANDOFF",
                "title": "Vision handoff memory check",
                "raw_goal": "Complete action and see All Clear.",
                "start_url": f"http://127.0.0.1:{port}/",
                "subgoals": [
                    {
                        "id": "SG-1",
                        "order": 1,
                        "kind": "act",
                        "intent": "Finish workflow",
                        "inputs": {},
                        "postconditions": [
                            {
                                "id": "PC-1",
                                "kind": "text_visible",
                                "description": "All Clear status visible",
                                "expected_signals": ["All Clear"],
                                "required": True,
                                "immutable": True,
                            }
                        ],
                        "max_actions": 4,
                    }
                ],
            }
        )
        seen_handoff = {"recovery": "", "blocked": []}

        def _decider(ctx: TAODeciderContext) -> TAOAction:
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if ctx.last_vision_recovery:
                seen_handoff["recovery"] = ctx.last_vision_recovery
                seen_handoff["blocked"] = list(ctx.blocked_actions)
                return TAOAction(action="click", node_id=by_name["Finish"].node_id)
            if "All Clear" in by_name:
                return TAOAction(action="subgoal_done", evidence_node_ids=[by_name["All Clear"].node_id])
            return TAOAction(action="click", node_id=by_name["Noop"].node_id)

        def _vision(prompt: str, img_b64: str) -> str:
            return json.dumps({"action": "press", "key": "Escape"})

        runner = TAORunner(decider=_decider, vision_decider=_vision, quiet_ms=50)
        async with _chromium_page() as page:
            tr = await runner.run(page, contract)

        assert tr.all_passed is True
        assert tr.vision_fallbacks_used == 1
        assert "pressed Escape" in seen_handoff["recovery"]
        assert len(seen_handoff["blocked"]) >= 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_v523_emitter_combobox_postcondition_and_action_order_fidelity():
    """Verify combobox/attr-named visibility postconditions emit `toBeVisible()` (never `toContainText(attrName)`),
    chronological fill->click order is preserved even if a post-submit duplicate re-fill occurred,
    and native JS dialog steps emit `page.once("dialog", ...)`."""
    from agents.explorer_v2.tao_runner import ExecutedTAOStep, TAOExecutionTrace
    from schemas.execution_plan import TestContract
    from utils.v4_idiomatic_emitter import emit_idiomatic_spec

    contract = TestContract.from_dict(
        {
            "contract_id": "CT-V523-EMIT",
            "title": "Combobox visibility and chronological order",
            "raw_goal": "Open form, fill amount, submit, and handle dialog.",
            "start_url": "http://127.0.0.1:9000/app",
            "subgoals": [
                {
                    "id": "SG-1",
                    "order": 1,
                    "kind": "act",
                    "intent": "Open user selector",
                    "inputs": {},
                    "postconditions": [
                        {
                            "id": "PC-1",
                            "kind": "element_state",
                            "description": "User select dropdown is visible",
                            "expected_signals": ["dropdown"],
                            "required": True,
                            "immutable": True,
                            "verified_evidence": {
                                "kind": "element_state",
                                "node_id": "x2",
                                "locator_spec": "css=#acctPicker",
                                "role": "combobox",
                                "name": "acctPicker",
                                "name_source": "attr",
                                "observed_text": "acctPicker",
                                "states": {"editable": True},
                                "url": "http://127.0.0.1:9000/app",
                            },
                        }
                    ],
                    "max_actions": 4,
                },
                {
                    "id": "SG-2",
                    "order": 2,
                    "kind": "act",
                    "intent": "Submit amount and accept dialog",
                    "inputs": {"amount": "500"},
                    "postconditions": [
                        {
                            "id": "PC-2",
                            "kind": "text_visible",
                            "description": "Confirmation message visible",
                            "expected_signals": ["Saved 500"],
                            "required": True,
                            "immutable": True,
                            "verified_evidence": {
                                "kind": "text_visible",
                                "node_id": "x9",
                                "locator_spec": 'text="Saved 500"',
                                "role": "text",
                                "name": "Saved 500",
                                "name_source": "text",
                                "observed_text": "Saved 500",
                                "states": {},
                                "url": "http://127.0.0.1:9000/app",
                            },
                        }
                    ],
                    "max_actions": 6,
                },
            ],
        }
    )

    steps = [
        ExecutedTAOStep(step_index=1, subgoal_id="SG-1", action="click", locator_spec='role=button[name="Open"]'),
        ExecutedTAOStep(step_index=2, subgoal_id="SG-2", action="click", locator_spec='role=button[name="Send"]>>nth=0'),
        ExecutedTAOStep(
            step_index=3, subgoal_id="SG-2", action="fill", locator_spec='placeholder="amount"', input_template="500"
        ),
        ExecutedTAOStep(
            step_index=4,
            subgoal_id="SG-2",
            action="click",
            locator_spec='role=button[name="Send"]>>nth=1',
            dialogs_handled=[{"type": "alert", "message": "Item added"}],
        ),
        # Trailing post-submit duplicate re-fill must NOT delete step 3 or emit after step 4
        ExecutedTAOStep(
            step_index=5, subgoal_id="SG-2", action="fill", locator_spec='placeholder="amount"', input_template="500"
        ),
    ]
    trace = TAOExecutionTrace(
        contract=contract,
        steps=steps,
        subgoal_statuses={"SG-1": "passed", "SG-2": "passed"},
        all_passed=True,
    )
    spec_code = emit_idiomatic_spec(trace)

    assert 'toContainText("acctPicker")' not in spec_code
    assert 'await expect(page.locator("#acctPicker")).toBeVisible();' in spec_code
    assert 'page.once("dialog", (dialog) => { void dialog.accept(); });' in spec_code

    idx_tab = spec_code.index('.nth(0).click()')
    idx_fill = spec_code.index('.fill("500")')
    idx_submit = spec_code.index('.nth(1).click()')
    assert idx_tab < idx_fill < idx_submit
    assert spec_code.count('.fill("500")') == 1


@pytest.mark.asyncio
async def test_v523_zero_delta_click_reports_html5_invalid_field_and_handles_js_dialog():
    """Verify zero-delta click diagnostics surface native HTML5 `:invalid` validation messages,
    unnamed ARIA links never steal named probe links, and `PageTelemetryTracker` accepts & records JS dialogs."""
    from agents.explorer_v2.xray_observer import (
        PageTelemetryTracker,
        capture_xray_snapshot,
        compute_xray_diff,
        diagnose_zero_delta_click,
    )

    html = """<!doctype html><html><body>
      <main>
        <a href="#slide"><img src="data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==" /></a>
        <a href="#" id="add-btn" onclick="alert('Item added!'); return false;">Add item</a>
        <form onsubmit="document.getElementById('res').textContent='Booked'; return false;">
          <label for="req-date">Target Date</label>
          <input id="req-date" type="text" required />
          <button type="submit" id="sub-btn">Confirm</button>
        </form>
        <p id="res"></p>
      </main>
    </body></html>"""

    async with _chromium_page() as page:
        tracker = PageTelemetryTracker(page)
        try:
            await page.set_content(html)
            snap = await capture_xray_snapshot(page)
            names = [el.name for el in snap.elements]
            # Unnamed image link must NOT steal "Add item"
            assert "Add item" in names

            # 1. Zero-delta click on submit with empty `required` field -> reports HTML5 validationMessage
            sub_el = next(el for el in snap.elements if el.name == "Confirm")
            await page.locator("#sub-btn").click()
            tel_1 = tracker.drain_step_telemetry()
            diag = await diagnose_zero_delta_click(page, sub_el, tel_1)
            assert "HTML5 form validation blocked submit" in diag
            assert "Target Date" in diag

            # 2. Clicking `Add item` triggers native JS `alert('Item added!')` -> auto-accepted & recorded as meaningful delta
            await page.get_by_role("link", name="Add item", exact=True).click()
            await tracker.wait_for_settle(page, quiet_ms=50, timeout_ms=500)
            snap_after = await capture_xray_snapshot(page)
            tel_2 = tracker.drain_step_telemetry()
            assert len(tel_2.dialogs) == 1
            assert tel_2.dialogs[0].dialog_type == "alert"
            assert tel_2.dialogs[0].message == "Item added!"
            diff_2 = compute_xray_diff(snap, snap_after, tel_2)
            assert diff_2.has_meaningful_delta is True
        finally:
            tracker.detach()


@pytest.mark.asyncio
async def test_v524_aria_parser_keeps_multiword_table_cells_and_inline_label_radios():
    """Verify native `aria_snapshot()` preserves multi-word table cells (inline & nested)
    AND inline `<label><input type='radio'> Option</label>` controls in INTERACTIVE CONTROLS."""
    from agents.explorer_v2.xray_observer import (
        _build_elements_from_aria_and_probe,
        capture_xray_snapshot,
        format_for_llm,
    )

    # 1. Pure parser + merger check for nested & unmatched ARIA table cells
    aria_yaml = """- table:
  - rowgroup:
    - row "Pic Title Price":
      - cell "Pic"
      - cell "Title"
      - cell "Price"
  - rowgroup:
    - row "Alpha Widget Pro 360":
      - cell:
        - img
      - cell "Alpha Widget Pro"
      - cell:
        - paragraph: "360 USD"
"""
    probe_stub = {
        "has_open_modal": False,
        "named_link_hrefs": [],
        "elements": [
            {
                "role": "columnheader",
                "tag": "th",
                "zone": "main",
                "name": "Title",
                "name_source": "text",
                "bbox": [10, 10, 80, 20],
                "offscreen": None,
                "states": {},
            }
        ],
    }
    merged = _build_elements_from_aria_and_probe(aria_yaml, probe_stub)
    cell_names = [el.name for el in merged if el.role in ("cell", "gridcell", "columnheader", "rowheader")]
    assert "Alpha Widget Pro" in cell_names
    assert "360 USD" in cell_names
    assert "Title" in cell_names

    # 2. Real Chromium check for inline `<label><input type="radio"> Option B</label>` + table cell
    html = """<!doctype html><html><body>
      <main>
        <form>
          <label class="radio-inline"><input type="radio" name="plan" value="A" checked /> Plan Alpha</label>
          <label class="radio-inline"><input type="radio" name="plan" value="B" /> Plan Beta</label>
        </form>
        <table>
          <thead><tr><th>Item</th><th>Cost</th></tr></thead>
          <tbody><tr><td><img width="16" height="16" src="data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw==" /></td><td>Deluxe Travel Mug</td><td>45</td></tr></tbody>
        </table>
      </main>
    </body></html>"""
    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)
        radios = [el for el in snap.elements if el.role == "radio"]
        assert any(el.name == "Plan Beta" for el in radios)
        cells = [el for el in snap.elements if el.role in ("cell", "columnheader")]
        assert any(el.name == "Deluxe Travel Mug" for el in cells)
        rendered = format_for_llm(snap)
        idx_int = rendered.index("INTERACTIVE CONTROLS")
        idx_txt = rendered.index("VISIBLE TEXT & CONTENT")
        assert idx_int < rendered.index('[radio] "Plan Beta"') < idx_txt


@pytest.mark.asyncio
async def test_v524_subgoal_blocked_triggers_vision_and_emitter_guards_tab_switch_fill():
    """Verify `subgoal_blocked` escalates once to 1-shot SoM vision fallback (`vision_trigger='subgoal_blocked'`)
    before exiting, AND `emit_idiomatic_spec` emits a web-first readiness wait on the new tab's submit button
    before `.fill(...)` on a reused input locator."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from agents.explorer_v2.tao_runner import ExecutedTAOStep, TAOExecutionTrace
    from schemas.execution_plan import TestContract
    from utils.v4_idiomatic_emitter import emit_idiomatic_spec

    # 1. Emitter SPA tab-switch readiness wait check
    tab_contract = TestContract.from_dict(
        {
            "contract_id": "CT-V524-TAB",
            "title": "SPA tab switch readiness",
            "raw_goal": "Switch tabs and fill amount twice.",
            "start_url": "http://127.0.0.1:9000/tabs",
            "subgoals": [
                {
                    "id": "SG-1",
                    "order": 1,
                    "kind": "act",
                    "intent": "Tab A submit",
                    "inputs": {"amount": "100"},
                    "postconditions": [
                        {
                            "id": "PC-1",
                            "kind": "text_visible",
                            "description": "Tab A done",
                            "expected_signals": ["Tab A OK"],
                            "required": True,
                            "immutable": True,
                            "verified_evidence": {
                                "kind": "text_visible",
                                "node_id": "x9",
                                "locator_spec": 'text="Tab A OK"',
                                "role": "text",
                                "name": "Tab A OK",
                                "name_source": "text",
                                "observed_text": "Tab A OK",
                                "states": {},
                                "url": "http://127.0.0.1:9000/tabs",
                            },
                        }
                    ],
                    "max_actions": 5,
                },
                {
                    "id": "SG-2",
                    "order": 2,
                    "kind": "act",
                    "intent": "Tab B submit",
                    "inputs": {"amount": "50"},
                    "postconditions": [
                        {
                            "id": "PC-2",
                            "kind": "text_visible",
                            "description": "Tab B done",
                            "expected_signals": ["Tab B OK"],
                            "required": True,
                            "immutable": True,
                            "verified_evidence": {
                                "kind": "text_visible",
                                "node_id": "x10",
                                "locator_spec": 'text="Tab B OK"',
                                "role": "text",
                                "name": "Tab B OK",
                                "name_source": "text",
                                "observed_text": "Tab B OK",
                                "states": {},
                                "url": "http://127.0.0.1:9000/tabs",
                            },
                        }
                    ],
                    "max_actions": 5,
                },
            ],
        }
    )
    tab_steps = [
        ExecutedTAOStep(step_index=1, subgoal_id="SG-1", action="click", locator_spec='role=button[name="Tab A"]'),
        ExecutedTAOStep(step_index=2, subgoal_id="SG-1", action="fill", locator_spec='placeholder="amount"', input_template="100"),
        ExecutedTAOStep(step_index=3, subgoal_id="SG-1", action="click", locator_spec='role=button[name="Send A"]'),
        ExecutedTAOStep(step_index=4, subgoal_id="SG-2", action="click", locator_spec='role=button[name="Tab B"]'),
        ExecutedTAOStep(step_index=5, subgoal_id="SG-2", action="fill", locator_spec='placeholder="amount"', input_template="50"),
        ExecutedTAOStep(step_index=6, subgoal_id="SG-2", action="click", locator_spec='role=button[name="Send B"]'),
    ]
    spec_ts = emit_idiomatic_spec(
        TAOExecutionTrace(
            contract=tab_contract,
            steps=tab_steps,
            subgoal_statuses={"SG-1": "passed", "SG-2": "passed"},
            all_passed=True,
        )
    )
    idx_tab_b = spec_ts.index('getByRole("button", { name: "Tab B", exact: true }).click()')
    idx_wait_send_b = spec_ts.index('expect(page.getByRole("button", { name: "Send B", exact: true })).toBeVisible()')
    idx_fill_50 = spec_ts.index('.fill("50")')
    assert idx_tab_b < idx_wait_send_b < idx_fill_50

    # 2. `subgoal_blocked` escalates once to Vision (`vision_trigger="subgoal_blocked"`) and recovers
    html = """<!doctype html><html><body>
      <main>
        <button id="reveal" type="button" onclick="document.getElementById('status').textContent='Unblocked OK';">Reveal</button>
        <div id="status" role="status"></div>
      </main>
    </body></html>"""

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        blk_contract = TestContract.from_dict(
            {
                "contract_id": "CT-V524-BLK",
                "title": "Blocked escalates to Vision",
                "raw_goal": "Reveal status.",
                "start_url": f"http://127.0.0.1:{port}/",
                "subgoals": [
                    {
                        "id": "SG-1",
                        "order": 1,
                        "kind": "act",
                        "intent": "Reveal status",
                        "inputs": {},
                        "postconditions": [
                            {
                                "id": "PC-1",
                                "kind": "text_visible",
                                "description": "Unblocked OK visible",
                                "expected_signals": ["Unblocked OK"],
                                "required": True,
                                "immutable": True,
                            }
                        ],
                        "max_actions": 4,
                    }
                ],
            }
        )
        vis_called = {"n": 0}

        def _blocking_decider(ctx: TAODeciderContext) -> TAOAction:
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if "Unblocked OK" in by_name:
                return TAOAction(action="subgoal_done", evidence_node_ids=[by_name["Unblocked OK"].node_id])
            return TAOAction(action="subgoal_blocked", reason="Control looks missing in text view")

        def _vision_recover(prompt: str, img_b64: str) -> str:
            import re as _re

            vis_called["n"] += 1
            m = _re.search(r'(x\d+)\s+\[button\]\s+"Reveal"', prompt)
            assert m
            return json.dumps({"action": "click", "node_id": m.group(1)})

        runner = TAORunner(decider=_blocking_decider, vision_decider=_vision_recover, quiet_ms=50)
        async with _chromium_page() as page:
            tr = await runner.run(page, blk_contract)

        assert tr.all_passed is True
        assert vis_called["n"] == 1
        assert tr.vision_fallbacks_used == 1
        assert any(r.vision_fallback_used and r.vision_trigger == "subgoal_blocked" for r in tr.turn_records)
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_v525_stubborn_popover_dismissal_via_tab_and_emitter_preservation(tmp_path):
    """Verify a floating datepicker popup that ignores Escape and closes on Tab/blur:
    1) reports exact pointer-interception telemetry + Tab/blur dismissal hint,
    2) dismisses cleanly via `press('Tab')` so the covered radio button becomes clickable,
    3) preserves `await page.keyboard.press("Tab");` in the emitted `.spec.ts` passing the single AST gate."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from schemas.execution_plan import TestContract
    from utils.v4_idiomatic_emitter import emit_and_validate_v4_idiomatic

    html = """<!doctype html><html><body style="padding:24px;font-family:sans-serif;">
      <main>
        <h1>Schedule Form</h1>
        <label for="dt">Visit Date</label>
        <input id="dt" type="text" onfocus="openPop()" onblur="closePop()" />
        <div id="pop" role="dialog" style="display:none;position:fixed;left:16px;top:64px;width:280px;height:140px;background:#fff;border:2px solid #333;z-index:999;">
          <table><tr><td class="day">28</td><td class="day">29</td><td class="day">30</td></tr></table>
        </div>
        <div style="margin-top:20px;">
          <label><input id="opt-b" type="radio" name="tier" value="Standard" /> Standard Tier</label>
        </div>
        <button id="next-btn" type="button" style="margin-top:40px;">Next</button>
      </main>
      <script>
        function openPop() { document.getElementById('pop').style.display = 'block'; }
        function closePop() { document.getElementById('pop').style.display = 'none'; }
        document.getElementById('dt').addEventListener('keydown', (e) => {
          if (e.key === 'Escape') { e.preventDefault(); }
        });
      </script>
    </body></html>"""

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        contract = TestContract.from_dict(
            {
                "contract_id": "CT-V525-POPOVER",
                "title": "Stubborn datepicker dismissal via Tab",
                "raw_goal": "Fill visit date and select Standard Tier.",
                "start_url": f"http://127.0.0.1:{port}/",
                "subgoals": [
                    {
                        "id": "SG-1",
                        "order": 1,
                        "kind": "act",
                        "intent": "Fill visit date, dismiss popover, and select Standard Tier",
                        "inputs": {"date": "30/12/2026"},
                        "postconditions": [
                            {
                                "id": "PC-1",
                                "kind": "element_state",
                                "description": "Standard Tier radio is checked",
                                "expected_signals": ["Standard Tier"],
                                "required": True,
                                "immutable": True,
                            }
                        ],
                        "max_actions": 6,
                    }
                ],
            }
        )
        state = {"step": 0, "saw_escape_hint": False}

        def _decider(ctx: TAODeciderContext) -> TAOAction:
            if "Escape did NOT close the blocking overlay" in (ctx.recoverable_feedback or ""):
                state["saw_escape_hint"] = True
            by_name = {el.name: el for el in ctx.snapshot.elements}
            state["step"] += 1
            if state["step"] == 1:
                return TAOAction(action="fill", node_id=by_name["Visit Date"].node_id, value="30/12/2026")
            if state["step"] == 2:
                return TAOAction(action="press", key="Escape")
            if state["step"] == 3:
                return TAOAction(action="press", key="Tab")
            if "Standard Tier" in by_name and not by_name["Standard Tier"].states.get("checked"):
                return TAOAction(action="click", node_id=by_name["Standard Tier"].node_id)
            return TAOAction(action="subgoal_done", evidence_node_ids=[by_name["Standard Tier"].node_id])

        runner = TAORunner(decider=_decider, quiet_ms=50)
        async with _chromium_page() as page:
            tr = await runner.run(page, contract)

        assert tr.all_passed is True, f"Expected Tab dismissal to unblock radio, got: {tr.failure_reason}"
        assert state["saw_escape_hint"] is True
        spec_path, ast_report = emit_and_validate_v4_idiomatic(tr, tmp_path / "out")
        spec_code = spec_path.read_text(encoding="utf-8")
        assert 'await page.keyboard.press("Tab");' in spec_code
        assert ast_report["passed"] is True, f"AST gate failed: {ast_report}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_v526_ablation_repair_retries_after_action_drop_guardrail_and_preserves_actions(tmp_path):
    """Verify `ablation_survived` performs an immediate guardrail-feedback retry when an action is dropped,
    includes the final SubGoal's `aria_snapshot`, preserves 100% of actions, and reaches `KILLED 1.0`."""
    from utils.v4_repair_loop import count_spec_actions, run_v4_verify_and_repair_loop

    spec_path = tmp_path / "booking.spec.ts"
    orig_spec = """import { test, expect } from '@playwright/test';

test('CT-BOOK: Booking workflow', async ({ page }) => {
  await page.goto('/book');
  await page.getByLabel('Enable Alerts', { exact: true }).check();
  await page.getByLabel('Notes', { exact: true }).fill('Priority request');
  await page.getByRole('button', { name: 'Confirm', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Booking Confirmed', exact: true })).toBeVisible();
});
"""
    spec_path.write_text(orig_spec, encoding="utf-8")

    # Attempt 1 drops `.check()` (3 -> 2 actions) -> must be rejected by guardrail
    bad_drop_spec = """import { test, expect } from '@playwright/test';

test('CT-BOOK: Booking workflow', async ({ page }) => {
  await page.goto('/book');
  await page.getByLabel('Notes', { exact: true }).fill('Priority request');
  await page.getByRole('button', { name: 'Confirm', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Booking Confirmed', exact: true })).toBeVisible();
  await expect(page.getByText('Priority request', { exact: true })).toBeVisible();
});
"""
    # Attempt 2 preserves all 3 actions and adds echoed confirmation assertions from final aria_snapshot
    good_spec = """import { test, expect } from '@playwright/test';

test('CT-BOOK: Booking workflow', async ({ page }) => {
  await page.goto('/book');
  await page.getByLabel('Enable Alerts', { exact: true }).check();
  await page.getByLabel('Notes', { exact: true }).fill('Priority request');
  await page.getByRole('button', { name: 'Confirm', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Booking Confirmed', exact: true })).toBeVisible();
  await expect(page.getByText('Alerts: Enabled', { exact: true })).toBeVisible();
  await expect(page.getByText('Priority request', { exact: true })).toBeVisible();
});
"""

    prompts_seen: list[str] = []

    def _mock_llm(prompt: str) -> str:
        prompts_seen.append(prompt)
        if len(prompts_seen) == 1:
            return json.dumps({"diagnosis": "Attempt 1 dropped an action", "updated_spec": bad_drop_spec})
        return json.dumps({"diagnosis": "Preserved all 3 actions and asserted echoed summary", "updated_spec": good_spec})

    ab_calls = {"n": 0}

    def _mock_ablation(p: Path) -> dict:
        ab_calls["n"] += 1
        if ab_calls["n"] == 1:
            return {
                "verdict": "SURVIVED",
                "killed_count": 1,
                "mutants_run": 3,
                "post_hardening_score": 0.3333,
                "survived_mutations": [{"actionIndex": 0, "action": "Locator.check(Enable Alerts)", "verdict": "SURVIVED"}],
            }
        return {
            "verdict": "KILLED",
            "killed_count": 3,
            "mutants_run": 3,
            "post_hardening_score": 1.0,
            "survived_mutations": [],
        }

    trace_payload = {
        "start_url": "http://127.0.0.1:9000/book",
        "planned_contract": {"raw_goal": "Book with alerts enabled and notes"},
        "turn_records": [],
        "subgoal_aria_snapshots": {
            "SG-1": "- heading \"Step 1\"",
            "SG-2": "- heading \"Step 2\"",
            "SG-3": "- heading \"Step 3\"",
            "SG-4": "- heading \"Step 4\"",
            "SG-5": "- heading \"Step 5\"",
            "SG-6": "- heading \"Booking Confirmed\"\n- paragraph: Alerts: Enabled\n- paragraph: Priority request",
        },
    }

    res = run_v4_verify_and_repair_loop(
        spec_path,
        out_dir=tmp_path,
        origin_url="http://127.0.0.1:9000",
        use_auth=False,
        verify_ablation=True,
        max_mutations=8,
        reset_state_cmd=None,
        env_values={},
        trace_payload=trace_payload,
        max_repair_rounds=2,
        repair_llm_callable=_mock_llm,
        playwright_runner=lambda _p: {"passed": True, "returncode": 0, "stdout": "1 passed", "stderr": ""},
        ablation_runner=_mock_ablation,
    )

    assert res["verdict"] == "PASSED"
    assert res["final_ablation"]["verdict"] == "KILLED"
    assert res["final_ablation"]["post_hardening_score"] == 1.0
    assert len(prompts_seen) == 2
    assert "FINAL PAGE ARIA SNAPSHOT (SG-6" in prompts_seen[0]
    assert "Alerts: Enabled" in prompts_seen[0]
    assert "REJECTED BY ANTI-CHEAT GUARDRAIL" in prompts_seen[1]
    assert "Copy ALL 3 existing action lines verbatim" in prompts_seen[1]
    assert count_spec_actions(spec_path.read_text(encoding="utf-8")) == 3
    assert res["repair_history"][0]["guardrail_retries"] == 1















