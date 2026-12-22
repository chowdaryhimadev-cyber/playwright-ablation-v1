"""Unit & integration tests for Stage 2.5.1: 3 universal upstream unblocks (zero website moulding)."""
from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.explorer_v2.perception import ObservedState
from agents.explorer_v2.runner import FlowExplorerV2Runner
from agents.explorer_v2.tool_guards import ToolGuards
from engine.run_workspace import RunWorkspace
from main_v5 import PipelineOrchestratorV5
from schemas import LifecycleStatus, TestExecutionResultsModel
from schemas.test_plan_ir import (
    ActionKind,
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

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Password fill emitted by ts_emitter.ts passes real Node ast_validator.js Rule 8
# ---------------------------------------------------------------------------


def test_ts_emitter_password_fill_uses_env_fallback_and_passes_real_ast_rule8():
    ir = TestPlanIR(
        module_name="auth_form",
        pom_class_name="AuthFormPage",
        pom_instance_name="authFormPage",
        base_url="https://app.example.test",
        route_path="/auth-form",
        test_title="Submit auth form",
        locators=[
            LocatorChainIR(
                property_name="passwordTextbox",
                role="textbox",
                match_mode=MatchMode.EXACT,
                value="Password",
            ),
            LocatorChainIR(
                property_name="submitButton",
                role="button",
                match_mode=MatchMode.EXACT,
                value="Submit",
            ),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                steps=[
                    ActionStepIR(
                        kind=ActionKind.FILL,
                        target_property="passwordTextbox",
                        default_test_value="password123",
                    ),
                    ActionStepIR(
                        kind=ActionKind.CLICK,
                        target_property="submitButton",
                    ),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="/auth-form"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify submitted URL",
                    kind=AssertionKind.TO_HAVE_URL,
                    expected_regex_pattern=r"\/done",
                    expected_regex_flags="i",
                ),
            ),
        ],
    )

    run_tmp = REPO_ROOT / "qa-artifacts" / f"_pytest_v251_pw_{uuid.uuid4().hex[:8]}"
    out_dir = run_tmp / "output"
    pages_dir = out_dir / "pages"
    tests_dir = out_dir / "tests"
    pages_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    try:
        (pages_dir / "BasePage.ts").write_text(
            "import { Locator, Page } from '@playwright/test';\n"
            "export class BasePage {\n"
            "  public readonly root: Locator;\n"
            "  constructor(protected page: Page) { this.root = page.locator(':root'); }\n"
            "  public async waitForAppHydration(): Promise<void> { await this.page.waitForLoadState('domcontentloaded'); }\n"
            "}\n",
            encoding="utf-8",
        )
        ir_path = run_tmp / "ir.json"
        ir_path.write_text(ir.model_dump_json(indent=2), encoding="utf-8")
        pom_out = pages_dir / "auth_formPage.ts"
        spec_out = tests_dir / "auth_form.spec.ts"

        emit_proc = subprocess.run(
            ["node", str(REPO_ROOT / "validators" / "ts_emitter.js"), str(ir_path), str(pom_out), str(spec_out)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert emit_proc.returncode == 0, f"ts_emitter failed: {emit_proc.stdout}\n{emit_proc.stderr}"
        pom_code = pom_out.read_text(encoding="utf-8")
        assert 'process.env.TEST_PASSWORD || "password123"' in pom_code

        ast_env = {"QA_WORKSPACE_OUTPUT": str(out_dir.resolve()), **subprocess.os.environ}
        ast_proc = subprocess.run(
            ["node", str(REPO_ROOT / "validators" / "ast_validator.js"), str(pom_out), str(spec_out)],
            cwd=str(REPO_ROOT),
            env=ast_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert ast_proc.returncode == 0, f"ast_validator rejected emitted password env fallback:\n{ast_proc.stdout}\n{ast_proc.stderr}"
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 2. Same-origin 404/401 does NOT trigger skipped_5xx, while 500 DOES
# ---------------------------------------------------------------------------


def _build_orch(tmp_path: Path, *, network_errors: list[dict], console_errors: list[str] | None = None):
    run_id = "d" * 32
    ws = RunWorkspace(run_id, "https://app.example.test", tmp_path / run_id)
    ws.prepare()
    pages_dir = ws.output / "pages"
    tests_dir = ws.output / "tests"
    pages_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    pom_path = pages_dir / "homePage.ts"
    spec_path = tests_dir / "home.spec.ts"
    pom_path.write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "export class HomePage {\n"
        "  public readonly btn: Locator;\n"
        "  constructor(private page: Page) { this.btn = page.getByRole('button', { name: 'Old' }); }\n"
        "  async executeWorkflow() { await this.btn.click(); }\n"
        "}\n",
        encoding="utf-8",
    )
    spec_path.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('flow', async ({ page }) => {\n"
        "  await page.goto('/');\n"
        "  await expect(page.getByText('Done')).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )
    ev_dir = ws.root / "core" / "exec1"
    ev_dir.mkdir(parents=True, exist_ok=True)
    report_path = ev_dir / "execution.json"
    report_path.write_text(
        json.dumps({
            "tests": [{
                "file": str(spec_path),
                "observations": [{
                    "snapshot": '- button "New"',
                    "network_errors": network_errors,
                    "page_errors": [],
                    "console_errors": console_errors or [],
                }],
            }]
        }),
        encoding="utf-8",
    )
    contract = SimpleNamespace(
        status=LifecycleStatus.FAILED,
        generated_files=SimpleNamespace(spec_file=str(spec_path), pom_file=str(pom_path)),
        generation_binding=None,
        test_results=TestExecutionResultsModel(
            run_id=run_id,
            passed=False,
            fail_count=1,
            runner_exit_code=1,
            evidence_paths=[str(report_path)],
            runner_error="TimeoutError: waiting for Old",
        ),
        qualification_status=None,
        golden_baseline=None,
        save=lambda: None,
    )
    orch = object.__new__(PipelineOrchestratorV5)
    orch.run_id = run_id
    orch.run_artifacts = ws.root
    orch.base_url = "https://app.example.test"
    orch._workspace = ws
    orch.use_auth = False
    orch.headless = True
    orch.verify_ablation = False
    orch.storage_state_path = None
    orch.extra_http_headers = None
    orch.setup_cmd = None
    orch.teardown_cmd = None
    orch.run_id_prefix = "test-v251"
    orch.discovered_modules = ["home"]
    orch.contracts = {"home": contract}
    orch.journey_contracts = {}
    orch.adversarial_contracts = {}
    orch.visual_contracts = {}
    orch.pr_contracts = {}
    orch._executed_results = {("core", "home"): contract.test_results}
    orch._pipeline_error = ""
    return orch, contract, pom_path


@pytest.mark.asyncio
async def test_same_origin_404_and_401_do_not_block_active_healer_while_500_does(tmp_path: Path, monkeypatch):
    # Case A: Same-origin 401 + 404 -> ActiveHealer MUST run and repair
    orch_4xx, contract_4xx, pom_4xx = _build_orch(
        tmp_path / "case_4xx",
        network_errors=[
            {"status": 401, "url": "https://app.example.test/auth/ping"},
            {"status": 404, "url": "https://app.example.test/assets/logo.svg"},
        ],
        console_errors=[
            "Failed to load resource: the server responded with a status of 401 ()",
            "Failed to load resource: the server responded with a status of 404 ()",
        ],
    )
    healed_pom = pom_4xx.read_text(encoding="utf-8").replace("Old", "New")
    monkeypatch.setattr("engine.repair_candidates.read_candidate_inventories", lambda *a, **kw: [])
    monkeypatch.setattr(
        "agents.healer_v2.ActiveHealer.propose_pom_patch",
        AsyncMock(return_value={"thought": "Updated button name", "fixed_pom": healed_pom}),
    )
    monkeypatch.setattr("utils.repair_integrity.validate_active_healer_patch", lambda **kw: (True, "ok"))
    monkeypatch.setattr(
        "engine.playwright_runner.execute_suite",
        AsyncMock(return_value={"home": TestExecutionResultsModel(run_id=orch_4xx.run_id, passed=True, pass_count=1, runner_exit_code=0)}),
    )

    await orch_4xx._phase_self_healing()
    assert contract_4xx.status == LifecycleStatus.HEALED
    assert orch_4xx._repair_telemetry["home"]["active_healer_status"] == "repaired"

    # Case B: Same-origin 500 -> MUST still skip as skipped_5xx
    orch_500, contract_500, _ = _build_orch(
        tmp_path / "case_500",
        network_errors=[{"status": 500, "url": "https://app.example.test/api/orders"}],
    )
    propose_500 = AsyncMock()
    monkeypatch.setattr("agents.healer_v2.ActiveHealer.propose_pom_patch", propose_500)

    await orch_500._phase_self_healing()
    assert propose_500.await_count == 0
    assert contract_500.status == LifecycleStatus.FAILED
    assert orch_500._repair_telemetry["home"]["active_healer_status"] == "skipped_5xx"


# ---------------------------------------------------------------------------
# 3. Explorer Turn-1 0-action premature gap -> scroll recovery & no-op repeat click guidance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_explorer_turn1_zero_action_premature_gap_rejects_and_prompts_scroll(monkeypatch):
    from agents.explorer_v2.runner import ExplorerV2Decision

    captured_prompts: list[str] = []
    decisions = iter([
        ExplorerV2Decision(action="gap", reason="Target control not visible", goal_achieved=False, is_request_satisfied=False),
        ExplorerV2Decision(action="gap", reason="Still not found after nudge", goal_achieved=False, is_request_satisfied=False),
    ])

    async def _fake_request_decision(self, prompt: str):
        captured_prompts.append(prompt)
        return next(decisions)

    state = ObservedState(
        url="https://app.example.test/tabs",
        snapshot='- main:\n  - heading "Overview"\n',
        rendered_text="Overview",
        controls=[],
        page_info={"viewport_height": 720, "page_height": 2200, "pixels_below": 1480},
    )

    class _FakeMCP:
        async def call_tool(self, tool, args):
            return ""

    monkeypatch.setattr(FlowExplorerV2Runner, "_request_decision", _fake_request_decision)
    monkeypatch.setattr("agents.explorer_v2.perception.LosslessPerception.observe", AsyncMock(return_value=state))

    runner = FlowExplorerV2Runner(_FakeMCP(), "https://app.example.test")
    res = await runner.run(
        module="https://app.example.test/tabs",
        intent="Click the 'Details' tab and verify its panel is visible.",
        max_actions=6,
    )
    assert res["status"] == "gap"
    # Must have rejected Turn-1 premature gap and sent a 2nd turn with PREMATURE_GAP_REJECTED + scroll instruction
    assert len(captured_prompts) == 2
    assert "PREMATURE_GAP_REJECTED" in captured_prompts[1]
    assert "scroll" in captured_prompts[1].lower()


def test_repeat_cycle_warning_injects_completion_check_guidance():
    guards = ToolGuards("https://app.example.test")
    tgt = {"role": "link", "name": "Article", "ref": "e10"}
    d1 = guards.before_tool_call("click", tgt, "https://app.example.test/doc/1", state_fingerprint="fp1")
    assert d1.allowed is True
    d2 = guards.before_tool_call("click", tgt, "https://app.example.test/doc/1", state_fingerprint="fp1")
    assert d2.allowed is False
    assert d2.code == "REPEAT_CYCLE_WARNING"
    assert "already visible" in d2.message.lower()
    assert "finish" in d2.message.lower()
