import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from validators import action_ablation
from validators.report_exporters import render_junit_xml, render_markdown_summary
from validators.run_budget import RunBudgetTracker


def test_gate2_killed_coupled_vs_infra_error_strict_causality():
    marker = action_ablation.STEP_K_MARKER

    # Post-step-k downstream locator timeout on clean baseline -> KILLED_COUPLED
    cls, det = action_ablation.classify_single_action_outcome(
        1,
        f"{marker}\nError: locator.click: Timeout 6000ms exceeded.\nCall log:\n  - waiting for getByRole('button', {{ name: 'Confirm' }})",
        normal_passed=True,
    )
    assert (cls, det) == ("killed", "KILLED_COUPLED")

    # Pre-step-k locator timeout (no marker) -> INFRA_ERROR
    cls, det = action_ablation.classify_single_action_outcome(
        1,
        "Error: locator.click: Timeout 6000ms exceeded.\nCall log:\n  - waiting for getByRole('button', { name: 'Login' })",
        normal_passed=True,
    )
    assert (cls, det) == ("errored", "INFRA_ERROR")

    # Page crash even after marker -> INFRA_ERROR
    cls, det = action_ablation.classify_single_action_outcome(
        1,
        f"{marker}\nError: page.click: Page crashed",
        normal_passed=True,
    )
    assert (cls, det) == ("errored", "INFRA_ERROR")

    # HTTP 5xx even after marker -> INFRA_ERROR
    cls, det = action_ablation.classify_single_action_outcome(
        1,
        f"{marker}\nError: HTTP 503 Service Unavailable waiting for locator",
        normal_passed=True,
    )
    assert (cls, det) == ("errored", "INFRA_ERROR")

    # Dirty baseline (normal_passed=False) -> INFRA_ERROR
    cls, det = action_ablation.classify_single_action_outcome(
        1,
        f"{marker}\nError: expect(locator).toBeVisible() failed",
        normal_passed=False,
    )
    assert (cls, det) == ("errored", "INFRA_ERROR")

    # Direct expect() assertion failure -> KILLED_DIRECT
    cls, det = action_ablation.classify_single_action_outcome(
        1,
        f"{marker}\nError: expect(locator).toHaveText('Saved') failed",
        normal_passed=True,
    )
    assert (cls, det) == ("killed", "KILLED_DIRECT")


def test_gate2_worker_timeout_formula_clamp_and_config_injection(tmp_path: Path):
    assert action_ablation.compute_ablation_worker_timeout_ms(None) == 6000
    assert action_ablation.compute_ablation_worker_timeout_ms(0) == 6000
    assert action_ablation.compute_ablation_worker_timeout_ms(500) == 3000  # clamped min
    assert action_ablation.compute_ablation_worker_timeout_ms(1800) == 5400
    assert action_ablation.compute_ablation_worker_timeout_ms(5000) == 8000  # clamped max

    spec = tmp_path / "t.spec.ts"
    pom = tmp_path / "tPage.ts"
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('t', async ({ page }) => { await page.goto('/'); await expect(page.getByText('ok')).toBeVisible({ timeout: 9500 }); });\n",
        encoding="utf-8",
    )
    pom.write_text(
        "export class TPage {\n"
        "  async executeWorkflow() {\n"
        "    await this.btn.click();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    captured_cfg = {"text": ""}

    def fake_run(cmd, **kwargs):
        cfg_arg = next(a for a in cmd if str(a).startswith("--config="))
        cfg_path = Path(str(cfg_arg).split("=", 1)[1])
        captured_cfg["text"] = cfg_path.read_text(encoding="utf-8")
        return SimpleNamespace(returncode=1, stdout="Error: expect(locator).toBeVisible() failed", stderr="")

    with patch.object(action_ablation.subprocess, "run", side_effect=fake_run):
        action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
            baseline_step_ms=1500,
        )

    assert "actionTimeout: 4500" in captured_cfg["text"]
    assert "expect: { timeout: 9500 }" in captured_cfg["text"]


def test_gate2_multistep_coupled_workflow_reports_direct_coupled_and_cap_reached_without_budget_exceeded(tmp_path: Path):
    spec = tmp_path / "wizard.spec.ts"
    pom = tmp_path / "wizardPage.ts"
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('wizard', async ({ page }) => { await page.goto('/w'); await expect(page.getByText('Done')).toBeVisible(); });\n",
        encoding="utf-8",
    )
    pom.write_text(
        "export class WizardPage {\n"
        "  async executeWorkflow() {\n"
        "    await this.step1Btn.click();\n"
        "    await this.step2Input.fill('val');\n"
        "    await this.step3Confirm.click();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    # Verify STEP_K_MARKER is injected into staged mutants
    muts = action_ablation.generate_single_action_mutants(pom.read_text(encoding="utf-8"), spec.read_text(encoding="utf-8"))
    assert len(muts) == 3
    assert all(f"console.log('{action_ablation.STEP_K_MARKER}')" in m["ablated_pom"] for m in muts)

    call_n = {"n": 0}

    def fake_run(cmd, **kwargs):
        call_n["n"] += 1
        if call_n["n"] == 1:
            return SimpleNamespace(
                returncode=1,
                stdout=f"{action_ablation.STEP_K_MARKER}\nError: locator.click: Timeout 6000ms exceeded.\n  - waiting for getByRole('button', {{ name: 'Step 2' }})",
                stderr="",
            )
        return SimpleNamespace(
            returncode=1,
            stdout=f"{action_ablation.STEP_K_MARKER}\nError: expect(locator).toBeVisible() failed",
            stderr="",
        )

    tracker = RunBudgetTracker(max_mutations=2)
    with patch.object(action_ablation.subprocess, "run", side_effect=fake_run):
        res = action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
            max_mutations=2,
            budget_tracker=tracker,
        )

    assert res["killed_coupled_count"] == 1
    assert res["killed_direct_count"] == 1
    assert res["survived_count"] == 0
    assert res["infra_error_count"] == 0
    assert res["CAP_REACHED"] is True
    assert res["BUDGET_EXCEEDED"] is False
    assert res["mutation_score"] == 1.0

    md = render_markdown_summary(res)
    assert "KILLED_DIRECT | `1`" in md
    assert "KILLED_COUPLED | `1`" in md
    assert "CAP_REACHED | `True`" in md
    assert "BUDGET_EXCEEDED | `False`" in md
    assert "BUDGET_EXCEEDED**" not in md

    xml_str = render_junit_xml(res)
    root = ET.fromstring(xml_str)
    suite = root.find("testsuite")
    assert suite is not None
    assert suite.attrib["failures"] == "0"
    assert suite.attrib["errors"] == "0"
    assert "KILLED_COUPLED:" in xml_str


def test_gate2_hard_wall_time_and_token_limits_stamp_budget_exceeded():
    now = {"t": 10.0}
    wall_tracker = RunBudgetTracker(max_wall_seconds=5.0, clock_fn=lambda: now["t"])
    now["t"] = 16.0
    st = wall_tracker.to_status()
    assert st["BUDGET_EXCEEDED"] is True
    assert st["exceeded"] is True
    assert st["reason"] == "wall_time_exceeded"
    assert "BUDGET_EXCEEDED" in render_markdown_summary({"verdict": "KILLED", "budget_status": st})

    tok_tracker = RunBudgetTracker(max_llm_tokens=100, clock_fn=lambda: now["t"])
    tok_tracker.record_tokens(120)
    st2 = tok_tracker.to_status()
    assert st2["BUDGET_EXCEEDED"] is True
    assert st2["reason"] == "token_budget_exceeded"
