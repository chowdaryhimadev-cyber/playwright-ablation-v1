"""Unit tests for Stage 2.3: 2 internal bug fixes + ActiveHealer closed-loop wiring inside main_v5.py."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from engine.run_workspace import RunWorkspace
from main_v5 import PipelineOrchestratorV5
from schemas import LifecycleStatus, TestExecutionResultsModel
from utils.ir_compiler import build_locator_chain_ir
from utils.repair_integrity import validate_active_healer_patch
from utils.trace_synthesis import compact_workflow_trace


# ---------------------------------------------------------------------------
# Bug 1: 14 actions each with ~12 unchanged controls (<= 20 per step, >120 KB total) compact cleanly under 120,000
# ---------------------------------------------------------------------------


def test_multi_action_small_control_lists_compact_under_120k_without_overflow():
    snap = (
        "### Page\n- Page URL: https://shop.example.test/cart\n```yaml\n"
        "- main:\n"
        '  - button "Next Step" [ref=b1]\n'
        "```"
    )
    # 12 unchanged controls per step (<= 20 combined if before+after were <= 20, or 10 each = 20)
    base_controls = [
        {
            "key": f"ctrl_{k}",
            "tag": "input",
            "input_type": "text",
            "role": "textbox",
            "accessible_name": f"Field {k} " + ("x" * 280),
            "dom_value": "",
            "checked": None,
            "disabled": False,
            "visible": True,
            "container_role": "form",
            "container_name": "Checkout " + ("y" * 180),
        }
        for k in range(10)
    ]
    actions = []
    for i in range(14):
        actions.append({
            "sequence": i,
            "action": {"action": "click", "reason": f"Step {i}"},
            "target": {"role": "button", "name": "Next Step", "ref": "b1"},
            "before_snapshot": snap,
            "after_snapshot": snap,
            "before_url": "https://shop.example.test/cart",
            "after_url": "https://shop.example.test/cart",
            "observed_at": "2026-12-22T05:00:00+00:00",
            "before_rendered": '{"text": "Cart Step", "controls": []}',
            "after_rendered": '{"text": "Cart Step Updated", "controls": []}',
            "before_control_states": [dict(c) for c in base_controls],
            "after_control_states": [dict(c) for c in base_controls],
        })

    # Verify raw control_states alone exceed 120,000 chars
    raw_cs_chars = sum(
        len(json.dumps(a["before_control_states"])) + len(json.dumps(a["after_control_states"]))
        for a in actions
    )
    assert raw_cs_chars > 120_000

    compact = compact_workflow_trace({"status": "observed", "actions": actions}, max_characters=120_000)
    assert len(json.dumps(compact, ensure_ascii=False)) <= 120_000
    assert len(compact["actions"]) >= 1


# ---------------------------------------------------------------------------
# Bug 2: Unnamed <form> (c_role="form", c_anchor="") emits scope=None and passes TestPlanIR validation
# ---------------------------------------------------------------------------


def test_unnamed_form_container_emits_none_scope_and_passes_schema_validation():
    # 1. Unnamed checkbox inside unnamed <form> container with a safe 'main' landmark skips unnamed form
    loc = build_locator_chain_ir(
        "agreeCheckbox",
        {
            "role": "checkbox",
            "name": "",
            "container": {"role": "form", "anchor": ""},
            "landmark": {"role": "main", "name": ""},
            "observed_count": 2,
            "observed_index": 0,
        },
        snapshot_records=[],
    )
    assert loc.role == "checkbox"
    assert loc.container is not None and loc.container.role == "main"
    assert loc.nth_index == 0

    # 2. Non-ARIA text fallback with unnamed <form> landmark emits container=None and passes schema validation
    loc_text = build_locator_chain_ir(
        "submitLabel",
        {
            "role": "generic",
            "name": "",
            "dom_text": "Submit Form",
            "landmark": {"role": "form", "name": ""},
        },
        snapshot_records=[],
    )
    assert loc_text.container is None
    assert loc_text.value == "Submit Form"


# ---------------------------------------------------------------------------
# Stage 2 ActiveHealer Guards: reject force: true and deleted WORKFLOW_OUTCOME
# ---------------------------------------------------------------------------


def test_validate_active_healer_patch_rejects_force_true_and_deleted_outcome_assertion(tmp_path: Path):
    before_pom = (
        "import { Locator, Page } from '@playwright/test';\n"
        "export class SamplePage {\n"
        "  public readonly btn: Locator;\n"
        "  constructor(private page: Page) { this.btn = page.getByRole('button', { name: 'Go' }); }\n"
        "  async run() { await this.btn.click(); }\n"
        "}\n"
    )
    cheating_pom = before_pom.replace("this.btn.click()", "this.btn.click({ force: true })")
    spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('sample', async ({ page }) => {\n"
        "  // [CHECKPOINT: WORKFLOW_OUTCOME | step_1 | O1] Verify Done\n"
        "  // [PROVENANCE: EXPLICIT_INTENT] O1: Verify Done\n"
        "  await expect(page.getByText('Done')).toBeVisible();\n"
        "});\n"
    )
    ok_force, reason_force = validate_active_healer_patch(
        before_pom=before_pom,
        after_pom=cheating_pom,
        before_spec=spec,
        after_spec=spec,
    )
    assert ok_force is False
    assert "rejected_integrity" in reason_force and "force: true" in reason_force

    weakened_spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('sample', async ({ page }) => {\n"
        "  await page.goto('/');\n"
        "});\n"
    )
    ok_weak, reason_weak = validate_active_healer_patch(
        before_pom=before_pom,
        after_pom=before_pom,
        before_spec=spec,
        after_spec=weakened_spec,
    )
    assert ok_weak is False
    assert "rejected_integrity" in reason_weak


# ---------------------------------------------------------------------------
# Stage 2 Closed-Loop Integration inside PipelineOrchestratorV5._phase_self_healing()
# ---------------------------------------------------------------------------


def _build_orchestrator_with_failed_contract(
    tmp_path: Path,
    *,
    network_errors: list[dict] | None = None,
    console_errors: list[str] | None = None,
):
    run_id = "a" * 32
    ws = RunWorkspace(run_id, "https://app.example.test", tmp_path / run_id)
    ws.prepare()
    pages_dir = ws.output / "pages"
    tests_dir = ws.output / "tests"
    pages_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    (pages_dir / "BasePage.ts").write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "export class BasePage { public readonly root: Locator; constructor(protected page: Page) { this.root = page.locator(':root'); } }\n",
        encoding="utf-8",
    )
    pom_path = pages_dir / "homePage.ts"
    spec_path = tests_dir / "home.spec.ts"
    pom_path.write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "import { BasePage } from './BasePage';\n"
        "export class HomePage extends BasePage {\n"
        "  public readonly submitBtn: Locator;\n"
        "  constructor(page: Page) {\n"
        "    super(page);\n"
        "    this.submitBtn = this.root.getByRole('button', { name: 'Old Submit', exact: true });\n"
        "  }\n"
        "  public async executeWorkflow(): Promise<void> { await this.submitBtn.click(); }\n"
        "}\n",
        encoding="utf-8",
    )
    spec_path.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "import { HomePage } from '../pages/homePage';\n"
        "test('submit flow', async ({ page }) => {\n"
        "  const homePage = new HomePage(page);\n"
        "  await page.goto('/');\n"
        "  await homePage.executeWorkflow();\n"
        "  await expect(page.getByText('Saved')).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )

    ev_dir = ws.root / "core" / "exec1"
    ev_dir.mkdir(parents=True, exist_ok=True)
    report_path = ev_dir / "execution.json"
    report_path.write_text(
        json.dumps({
            "tests": [
                {
                    "file": str(spec_path),
                    "observations": [
                        {
                            "snapshot": '- main:\n  - button "Save Changes"\n',
                            "network_errors": network_errors or [],
                            "page_errors": [],
                            "console_errors": console_errors or [],
                        }
                    ],
                }
            ]
        }),
        encoding="utf-8",
    )
    (ev_dir / "playwright.json").write_text(
        json.dumps({
            "suites": [
                {
                    "specs": [
                        {
                            "tests": [
                                {
                                    "results": [
                                        {
                                            "error": {
                                                "message": "TimeoutError: waiting for getByRole('button', { name: 'Old Submit' })",
                                                "stack": "at homePage.ts:9",
                                            }
                                        }
                                    ]
                                }
                            ]
                        }
                    ]
                }
            ]
        }),
        encoding="utf-8",
    )

    contract = SimpleNamespace(
        status=LifecycleStatus.FAILED,
        generated_files=SimpleNamespace(spec_file=str(spec_path), pom_file=str(pom_path)),
        test_results=TestExecutionResultsModel(
            run_id=run_id,
            passed=False,
            fail_count=1,
            runner_exit_code=1,
            evidence_paths=[str(report_path)],
            runner_error="TimeoutError: waiting for Old Submit",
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
    orch.run_id_prefix = "test-run"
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
async def test_stage2_active_healer_repairs_locator_and_passes_retest(tmp_path: Path, monkeypatch):
    orch, contract, pom_path = _build_orchestrator_with_failed_contract(tmp_path)
    healed_pom = pom_path.read_text(encoding="utf-8").replace("Old Submit", "Save Changes")

    monkeypatch.setattr("engine.repair_candidates.read_candidate_inventories", lambda *a, **kw: [])
    monkeypatch.setattr(
        "agents.healer_v2.ActiveHealer.propose_pom_patch",
        AsyncMock(return_value={"thought": "Updated button name to Save Changes", "fixed_pom": healed_pom}),
    )
    monkeypatch.setattr("utils.repair_integrity.validate_active_healer_patch", lambda **kw: (True, "ok"))
    monkeypatch.setattr(
        "engine.playwright_runner.execute_suite",
        AsyncMock(return_value={"home": TestExecutionResultsModel(run_id=orch.run_id, passed=True, pass_count=1, runner_exit_code=0)}),
    )

    await orch._phase_self_healing()

    assert contract.status == LifecycleStatus.HEALED
    assert "Save Changes" in pom_path.read_text(encoding="utf-8")
    tel = orch._repair_telemetry["home"]
    assert tel["zero_token_applied"] is False
    assert tel["active_healer_attempts"] == 1
    assert tel["active_healer_status"] == "repaired"


@pytest.mark.asyncio
async def test_stage2_active_healer_skips_on_same_origin_5xx(tmp_path: Path, monkeypatch):
    orch, contract, _ = _build_orchestrator_with_failed_contract(
        tmp_path,
        network_errors=[{"status": 500, "url": "https://app.example.test/api/save"}],
    )
    propose_mock = AsyncMock()
    monkeypatch.setattr("agents.healer_v2.ActiveHealer.propose_pom_patch", propose_mock)

    await orch._phase_self_healing()

    assert propose_mock.await_count == 0
    assert contract.status == LifecycleStatus.FAILED
    assert orch._repair_telemetry["home"]["active_healer_status"] == "skipped_5xx"


@pytest.mark.asyncio
async def test_stage2_active_healer_stops_after_2_failed_attempts(tmp_path: Path, monkeypatch):
    orch, contract, pom_path = _build_orchestrator_with_failed_contract(tmp_path)
    orig_pom = pom_path.read_text(encoding="utf-8")
    bad_pom = orig_pom.replace("Old Submit", "Still Wrong")

    monkeypatch.setattr("engine.repair_candidates.read_candidate_inventories", lambda *a, **kw: [])
    propose_mock = AsyncMock(return_value={"thought": "Try Still Wrong", "fixed_pom": bad_pom})
    monkeypatch.setattr("agents.healer_v2.ActiveHealer.propose_pom_patch", propose_mock)
    monkeypatch.setattr("utils.repair_integrity.validate_active_healer_patch", lambda **kw: (True, "ok"))
    monkeypatch.setattr(
        "engine.playwright_runner.execute_suite",
        AsyncMock(return_value={"home": TestExecutionResultsModel(run_id=orch.run_id, passed=False, fail_count=1, runner_exit_code=1, runner_error="Still failed")}),
    )

    await orch._phase_self_healing()

    assert propose_mock.await_count == 2
    assert contract.status == LifecycleStatus.FAILED
    assert pom_path.read_text(encoding="utf-8") == orig_pom  # original POM cleanly restored
    tel = orch._repair_telemetry["home"]
    assert tel["active_healer_attempts"] == 2
    assert tel["active_healer_status"] == "exhausted"


# ---------------------------------------------------------------------------
# Stage 2.3.1: Real unmocked Node ast_validator.js Rule 10 + 3rd-party DNS + PUA stripping
# ---------------------------------------------------------------------------


def test_validate_active_healer_patch_real_ast_validator_allows_basepage_and_blocks_escapes():
    """Unmocked Node invocation of validators/ast_validator.js against a run's output/ layout."""
    import shutil
    import uuid

    repo_root = Path(__file__).resolve().parents[1]
    run_tmp = repo_root / "qa-artifacts" / f"_pytest_rule10_{uuid.uuid4().hex[:8]}"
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
            "  constructor(protected page: Page) {\n"
            "    this.root = page.locator(':root');\n"
            "  }\n"
            "  public async waitForAppHydration(): Promise<void> {\n"
            "    await this.page.waitForLoadState('domcontentloaded');\n"
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        pom_path = pages_dir / "samplePage.ts"
        spec_path = tests_dir / "sample.spec.ts"
        before_pom = (
            "import { Locator, Page } from '@playwright/test';\n"
            "import { BasePage } from './BasePage';\n"
            "export class SamplePage extends BasePage {\n"
            "  public readonly submitButton: Locator;\n"
            "  constructor(page: Page) {\n"
            "    super(page);\n"
            "    this.submitButton = this.root.getByRole('button', { name: 'Old Submit', exact: true });\n"
            "  }\n"
            "  public async executeStep1(): Promise<void> {\n"
            "    await this.submitButton.click();\n"
            "  }\n"
            "}\n"
        )
        (run_tmp / "escape.ts").write_text("export const leak = 1;\n", encoding="utf-8")
        legit_after_pom = before_pom.replace("Old Submit", "Save Changes")
        escape_after_pom = legit_after_pom.replace(
            "import { BasePage } from './BasePage';",
            "import { BasePage } from './BasePage';\nimport { leak } from '../../escape';\nvoid leak;",
        )
        force_after_pom = legit_after_pom.replace("this.submitButton.click()", "this.submitButton.click({ force: true })")
        spec_code = (
            "import { test, expect } from '@playwright/test';\n"
            "import { SamplePage } from '../pages/samplePage';\n"
            "test('submit flow', async ({ page }) => {\n"
            "  const samplePage = new SamplePage(page);\n"
            "  await page.goto('/');\n"
            "  await samplePage.waitForAppHydration();\n"
            "  await samplePage.executeStep1();\n"
            "  await expect(page.getByText('Saved', { exact: true })).toBeVisible();\n"
            "});\n"
        )
        pom_path.write_text(before_pom, encoding="utf-8")
        spec_path.write_text(spec_code, encoding="utf-8")

        ok, reason = validate_active_healer_patch(
            before_pom=before_pom,
            after_pom=legit_after_pom,
            before_spec=spec_code,
            after_spec=spec_code,
            pom_path=pom_path,
            spec_path=spec_path,
        )
        assert ok is True, f"Legit ./BasePage import should pass Rule 10, got: {reason}"

        ok_esc, reason_esc = validate_active_healer_patch(
            before_pom=before_pom,
            after_pom=escape_after_pom,
            before_spec=spec_code,
            after_spec=spec_code,
            pom_path=pom_path,
            spec_path=spec_path,
        )
        assert ok_esc is False
        assert "rejected_ast" in reason_esc and "Rule 10" in reason_esc

        ok_force, reason_force = validate_active_healer_patch(
            before_pom=before_pom,
            after_pom=force_after_pom,
            before_spec=spec_code,
            after_spec=spec_code,
            pom_path=pom_path,
            spec_path=spec_path,
        )
        assert ok_force is False
        assert "rejected_integrity" in reason_force and "force: true" in reason_force
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)


@pytest.mark.asyncio
async def test_stage2_active_healer_not_blocked_by_third_party_dns_console_noise(tmp_path: Path, monkeypatch):
    orch, contract, pom_path = _build_orchestrator_with_failed_contract(
        tmp_path,
        network_errors=[],
        console_errors=["Failed to load resource: net::ERR_NAME_NOT_RESOLVED"],
    )
    healed_pom = pom_path.read_text(encoding="utf-8").replace("Old Submit", "Save Changes")

    monkeypatch.setattr("engine.repair_candidates.read_candidate_inventories", lambda *a, **kw: [])
    monkeypatch.setattr(
        "agents.healer_v2.ActiveHealer.propose_pom_patch",
        AsyncMock(return_value={"thought": "Updated button name", "fixed_pom": healed_pom}),
    )
    monkeypatch.setattr("utils.repair_integrity.validate_active_healer_patch", lambda **kw: (True, "ok"))
    monkeypatch.setattr(
        "engine.playwright_runner.execute_suite",
        AsyncMock(return_value={"home": TestExecutionResultsModel(run_id=orch.run_id, passed=True, pass_count=1, runner_exit_code=0)}),
    )

    await orch._phase_self_healing()

    assert contract.status == LifecycleStatus.HEALED
    assert orch._repair_telemetry["home"]["active_healer_status"] == "repaired"


def test_assertion_noise_filter_strips_unicode_pua_glyphs_from_text_assertions():
    from schemas.test_plan_ir import AssertionIR, AssertionKind, ProvenanceTag, SpecCallIR
    from utils.assertion_noise_filter import filter_noisy_other_region_assertions, strip_pua_glyphs

    assert strip_pua_glyphs("\uf058 Action completed successfully!") == "Action completed successfully!"
    sc = SpecCallIR(
        step_type="assertion",
        assertion=AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.EXPLICIT_INTENT,
            description="Verify banner text",
            kind=AssertionKind.TO_CONTAIN_TEXT,
            target_property="bannerText",
            expected_value="\uf058 Action completed successfully!",
        ),
    )
    out = filter_noisy_other_region_assertions([sc], {})
    assert len(out) == 1
    assert out[0].assertion is not None
    assert out[0].assertion.expected_value == "Action completed successfully!"
