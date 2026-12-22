"""Unit & integration tests for Stage 2.4: Post-repair ablation + CI reporting, paired POM/Spec repair, and 1-shot Ablation Tightener."""
from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jsonschema import validate

from engine.run_workspace import RunWorkspace
from main_v5 import PipelineOrchestratorV5
from schemas import LifecycleStatus, TestExecutionResultsModel
from utils.repair_integrity import validate_active_healer_patch
from validators.run_budget import RunBudgetTracker

REPO_ROOT = Path(__file__).resolve().parents[1]
SARIF_SCHEMA = json.loads((REPO_ROOT / "tests" / "schemas" / "sarif-2.1.0.json").read_text(encoding="utf-8"))


def _make_orchestrator(tmp_path: Path, *, verify_ablation: bool = True):
    run_id = "b" * 32
    ws = RunWorkspace(run_id, "https://app.example.test", tmp_path / run_id)
    ws.prepare()
    pages_dir = ws.output / "pages"
    tests_dir = ws.output / "tests"
    pages_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    (pages_dir / "BasePage.ts").write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "export class BasePage {\n"
        "  public readonly root: Locator;\n"
        "  constructor(protected page: Page) { this.root = page.locator(':root'); }\n"
        "  public async waitForAppHydration(): Promise<void> { await this.page.waitForLoadState('domcontentloaded'); }\n"
        "}\n",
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
        "  await homePage.waitForAppHydration();\n"
        "  await homePage.executeWorkflow();\n"
        "  // [CHECKPOINT: WORKFLOW_OUTCOME | step_1 | O1] Verify saved banner\n"
        "  await expect(page.getByText('Saved', { exact: true })).toBeVisible();\n"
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
                            "snapshot": '- main:\n  - button "Save Changes"\n  - status: "Saved"\n  - text: "Order #42 confirmed"\n',
                            "network_errors": [],
                            "page_errors": [],
                            "console_errors": [],
                        }
                    ],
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
    orch.verify_ablation = verify_ablation
    orch.storage_state_path = None
    orch.extra_http_headers = None
    orch.setup_cmd = None
    orch.teardown_cmd = None
    orch.run_id_prefix = "test-v24"
    orch.ablation_mode = "single_action"
    orch.max_mutations = 6
    orch.ablation_workers = 1
    orch.serialize_hooks = False
    orch.min_mutation_score = None
    orch.budget_tracker = RunBudgetTracker()
    orch.report_md = str(tmp_path / "summary.md")
    orch.report_junit = str(tmp_path / "junit.xml")
    orch.report_sarif = str(tmp_path / "results.sarif.json")
    orch.discovered_modules = ["home"]
    orch.contracts = {"home": contract}
    orch.journey_contracts = {}
    orch.adversarial_contracts = {}
    orch.visual_contracts = {}
    orch.pr_contracts = {}
    orch._executed_results = {("core", "home"): contract.test_results}
    orch._pipeline_error = ""
    return orch, contract, pom_path, spec_path


# ---------------------------------------------------------------------------
# 1. Real write_ci_reports + mandatory post-repair ablation + SARIF 2.1.0
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_repair_runs_ablation_and_writes_valid_sarif_without_kwarg_error(tmp_path: Path, monkeypatch):
    orch, contract, pom_path, _ = _make_orchestrator(tmp_path, verify_ablation=True)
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
    ablation_mock = lambda *a, **kw: {
        "verdict": "KILLED",
        "ablation_mode": "single_action",
        "mutation_score": 1.0,
        "killed_direct_count": 1,
        "killed_coupled_count": 0,
        "survived_count": 0,
        "infra_error_count": 0,
        "mutations": [
            {"mutation_id": "m1", "step_index": 0, "action_kind": "click", "classification": "KILLED_DIRECT", "status": "killed"}
        ],
    }
    monkeypatch.setattr("validators.action_ablation.run_action_ablation", ablation_mock)

    await orch._phase_self_healing()

    assert contract.status == LifecycleStatus.HEALED
    assert orch._ablation_verdicts[("core", "home")] == "KILLED"
    assert Path(orch.report_md).exists()
    assert Path(orch.report_junit).exists()
    sarif_path = Path(orch.report_sarif)
    assert sarif_path.exists()
    validate(json.loads(sarif_path.read_text(encoding="utf-8")), SARIF_SCHEMA)


# ---------------------------------------------------------------------------
# 2. Paired Page.ts + .spec.ts repair passing real unmocked Node ast_validator.js
# ---------------------------------------------------------------------------


def test_paired_pom_and_spec_patch_passes_real_ast_validator_and_blocks_cheating():
    run_tmp = REPO_ROOT / "qa-artifacts" / f"_pytest_v24_pair_{uuid.uuid4().hex[:8]}"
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
        pom_path = pages_dir / "checkoutPage.ts"
        spec_path = tests_dir / "checkout.spec.ts"
        before_pom = (
            "import { Locator, Page } from '@playwright/test';\n"
            "import { BasePage } from './BasePage';\n"
            "export class CheckoutPage extends BasePage {\n"
            "  public readonly submitBtn: Locator;\n"
            "  constructor(page: Page) {\n"
            "    super(page);\n"
            "    this.submitBtn = this.root.getByRole('button', { name: 'Old Pay', exact: true });\n"
            "  }\n"
            "  public async executeStep1(): Promise<void> { await this.submitBtn.click(); }\n"
            "}\n"
        )
        before_spec = (
            "import { test, expect } from '@playwright/test';\n"
            "import { CheckoutPage } from '../pages/checkoutPage';\n"
            "test('checkout', async ({ page }) => {\n"
            "  const checkoutPage = new CheckoutPage(page);\n"
            "  await page.goto('/');\n"
            "  await checkoutPage.waitForAppHydration();\n"
            "  await checkoutPage.executeStep1();\n"
            "  // [CHECKPOINT: WORKFLOW_OUTCOME | step_1 | O1] Verify confirmation\n"
            "  await expect(page.getByText('Order Confirmed', { exact: true })).toBeVisible();\n"
            "});\n"
        )
        pom_path.write_text(before_pom, encoding="utf-8")
        spec_path.write_text(before_spec, encoding="utf-8")

        # Legitimate paired repair (fixes button name in POM + adds confirmation detail check in spec)
        after_pom = before_pom.replace("Old Pay", "Complete Purchase")
        after_spec = before_spec.replace(
            "  await expect(page.getByText('Order Confirmed', { exact: true })).toBeVisible();\n",
            "  await expect(page.getByText('Order Confirmed', { exact: true })).toBeVisible();\n"
            "  await expect(page.getByRole('heading', { name: 'Receipt' })).toBeVisible();\n",
        )
        ok, reason = validate_active_healer_patch(
            before_pom=before_pom,
            after_pom=after_pom,
            before_spec=before_spec,
            after_spec=after_spec,
            pom_path=pom_path,
            spec_path=spec_path,
        )
        assert ok is True, f"Legitimate paired patch should pass real AST + integrity, got: {reason}"

        # Cheating spec patch dropping WORKFLOW_OUTCOME assertion must be rejected
        dropped_spec = before_spec.replace(
            "  // [CHECKPOINT: WORKFLOW_OUTCOME | step_1 | O1] Verify confirmation\n"
            "  await expect(page.getByText('Order Confirmed', { exact: true })).toBeVisible();\n",
            "",
        )
        ok_drop, reason_drop = validate_active_healer_patch(
            before_pom=before_pom,
            after_pom=after_pom,
            before_spec=before_spec,
            after_spec=dropped_spec,
            pom_path=pom_path,
            spec_path=spec_path,
        )
        assert ok_drop is False and "rejected_integrity" in reason_drop

        # Cheating waitForTimeout in spec must be rejected
        sleep_spec = after_spec.replace(
            "await checkoutPage.executeStep1();",
            "await checkoutPage.executeStep1();\n  await page.waitForTimeout(1000);",
        )
        ok_sleep, reason_sleep = validate_active_healer_patch(
            before_pom=before_pom,
            after_pom=after_pom,
            before_spec=before_spec,
            after_spec=sleep_spec,
            pom_path=pom_path,
            spec_path=spec_path,
        )
        assert ok_sleep is False and "waitForTimeout" in reason_sleep
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 3. 1-shot Ablation Tightener: SURVIVED 1 -> 0 promotes, and non-improving rolls back
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ablation_tightener_reduces_survived_from_1_to_0_and_promotes(tmp_path: Path, monkeypatch):
    orch, contract, pom_path, spec_path = _make_orchestrator(tmp_path, verify_ablation=True)
    orig_spec = spec_path.read_text(encoding="utf-8")
    tightened_spec = orig_spec.replace(
        "  await expect(page.getByText('Saved', { exact: true })).toBeVisible();\n",
        "  await expect(page.getByText('Saved', { exact: true })).toBeVisible();\n"
        "  await expect(page.getByText('Order #42 confirmed')).toBeVisible();\n",
    )
    ab_before = {
        "verdict": "SURVIVED",
        "mutation_score": 0.5,
        "killed_direct_count": 1,
        "killed_coupled_count": 0,
        "survived_count": 1,
        "infra_error_count": 0,
        "survived_mutations": [{"mutation_id": "m2", "step_index": 1, "action_kind": "click", "target_property": "submitBtn"}],
    }
    ab_after = {
        "verdict": "KILLED",
        "mutation_score": 1.0,
        "killed_direct_count": 2,
        "killed_coupled_count": 0,
        "survived_count": 0,
        "infra_error_count": 0,
        "survived_mutations": [],
    }

    monkeypatch.setattr(
        "agents.healer_v2.ActiveHealer.propose_ablation_tightening",
        AsyncMock(return_value={"thought": "Assert Order #42 confirmed", "fixed_spec": tightened_spec}),
    )
    monkeypatch.setattr("utils.repair_integrity.validate_active_healer_patch", lambda **kw: (True, "ok"))
    monkeypatch.setattr(
        "engine.playwright_runner.execute_suite",
        AsyncMock(return_value={"home": TestExecutionResultsModel(run_id=orch.run_id, passed=True, pass_count=1, runner_exit_code=0)}),
    )
    monkeypatch.setattr("validators.action_ablation.run_action_ablation", lambda *a, **kw: dict(ab_after))

    new_ab, _ = await orch._run_one_shot_ablation_tightener(
        suite="core",
        check_id="home",
        contract=contract,
        result=contract.test_results,
        spec_p=spec_path,
        pom_p=pom_path,
        ir_path=None,
        ab_res=dict(ab_before),
    )

    assert new_ab["verdict"] == "KILLED"
    assert new_ab["survived_count"] == 0
    assert "Order #42 confirmed" in spec_path.read_text(encoding="utf-8")
    meta = new_ab["ablation_tightener"]
    assert meta["ablation_tighten_attempted"] is True
    assert meta["ablation_tighten_status"] == "improved"
    assert meta["survived_before"] == 1
    assert meta["survived_after"] == 0
    assert "Order #42 confirmed" in meta["tighten_spec_diff"]


@pytest.mark.asyncio
async def test_ablation_tightener_rolls_back_when_survived_does_not_decrease(tmp_path: Path, monkeypatch):
    orch, contract, pom_path, spec_path = _make_orchestrator(tmp_path, verify_ablation=True)
    orig_spec = spec_path.read_text(encoding="utf-8")
    weak_tightened_spec = orig_spec.replace(
        "  await expect(page.getByText('Saved', { exact: true })).toBeVisible();\n",
        "  await expect(page.getByText('Saved', { exact: true })).toBeVisible();\n"
        "  await expect(page.getByRole('main')).toBeVisible();\n",
    )
    ab_before = {
        "verdict": "SURVIVED",
        "mutation_score": 0.5,
        "killed_direct_count": 1,
        "killed_coupled_count": 0,
        "survived_count": 1,
        "infra_error_count": 0,
        "survived_mutations": [{"mutation_id": "m2", "step_index": 1, "action_kind": "click", "target_property": "submitBtn"}],
    }

    monkeypatch.setattr(
        "agents.healer_v2.ActiveHealer.propose_ablation_tightening",
        AsyncMock(return_value={"thought": "Add main check", "fixed_spec": weak_tightened_spec}),
    )
    monkeypatch.setattr("utils.repair_integrity.validate_active_healer_patch", lambda **kw: (True, "ok"))
    monkeypatch.setattr(
        "engine.playwright_runner.execute_suite",
        AsyncMock(return_value={"home": TestExecutionResultsModel(run_id=orch.run_id, passed=True, pass_count=1, runner_exit_code=0)}),
    )
    # Re-run ablation still has SURVIVED == 1 -> must roll back!
    monkeypatch.setattr("validators.action_ablation.run_action_ablation", lambda *a, **kw: dict(ab_before))

    res_ab, _ = await orch._run_one_shot_ablation_tightener(
        suite="core",
        check_id="home",
        contract=contract,
        result=contract.test_results,
        spec_p=spec_path,
        pom_p=pom_path,
        ir_path=None,
        ab_res=dict(ab_before),
    )

    assert res_ab["survived_count"] == 1
    assert spec_path.read_text(encoding="utf-8") == orig_spec
    meta = res_ab["ablation_tightener"]
    assert meta["ablation_tighten_attempted"] is True
    assert meta["ablation_tighten_status"] == "rolled_back"
    assert meta["survived_before"] == 1
    assert meta["survived_after"] == 1
