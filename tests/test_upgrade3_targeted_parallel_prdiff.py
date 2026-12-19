import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from validators import action_ablation
from validators.pr_diff_filter import filter_specs_by_changed_files


def _write_pom_and_spec(tmp_path: Path) -> tuple[Path, Path]:
    spec = tmp_path / "checkout.spec.ts"
    pom = tmp_path / "checkoutPage.ts"
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "import { CheckoutPage } from './checkoutPage';\n"
        "test('checkout', async ({ page }) => {\n"
        "  await page.goto('/shop');\n"
        "  await expect(page.getByText('Order Confirmed')).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )
    pom.write_text(
        "export class CheckoutPage {\n"
        "  async executeWorkflow() {\n"
        "    await this.usernameInput.fill('alice');\n"
        "    await this.loginBtn.click();\n"
        "    await this.addCartBtn.click();\n"
        "    await this.couponInput.fill('SAVE10');\n"
        "    await this.submitBtn.click();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    return spec, pom


def test_single_action_preserves_auth_prefix_and_computes_mutation_score(tmp_path: Path):
    spec, pom = _write_pom_and_spec(tmp_path)
    mutants = action_ablation.generate_single_action_mutants(
        pom.read_text(encoding="utf-8"),
        spec.read_text(encoding="utf-8"),
        auth_boundary_mode="explicit_steps",
        setup_boundary_steps=2,
    )
    assert len(mutants) == 3
    assert [m["target_property"] for m in mutants] == ["addCartBtn", "couponInput", "submitBtn"]
    assert all("usernameInput.fill" in m["ablated_pom"] and "// [ABLATED] await this.usernameInput" not in m["ablated_pom"] for m in mutants)

    # M1 killed, M2 survived, M3 killed => mutation_score = 2/3
    call_idx = {"n": 0}

    def fake_run(cmd, **kwargs):
        call_idx["n"] += 1
        if call_idx["n"] == 2:
            return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")
        return SimpleNamespace(returncode=1, stdout="Error: expect(locator).toBeVisible() failed", stderr="")

    with patch.object(action_ablation.subprocess, "run", side_effect=fake_run):
        res = action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
            setup_boundary_steps=2,
        )

    assert [r["classification"] for r in res["single_action_results"]] == ["killed", "survived", "killed"]
    assert len(res["survived_mutations"]) == 1
    assert res["survived_mutations"][0]["target_property"] == "couponInput"
    assert abs(res["mutation_score"] - (2 / 3)) < 1e-6


def test_single_action_timeout_classified_errored_and_excluded_from_score_denominator(tmp_path: Path):
    spec, pom = _write_pom_and_spec(tmp_path)
    call_idx = {"n": 0}

    def fake_run(cmd, **kwargs):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return SimpleNamespace(returncode=1, stdout="Error: expect(locator).toBeVisible() failed", stderr="")
        if call_idx["n"] == 2:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)
        return SimpleNamespace(returncode=0, stdout="1 passed", stderr="")

    with patch.object(action_ablation.subprocess, "run", side_effect=fake_run):
        res = action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
            setup_boundary_steps=2,
        )

    assert [r["classification"] for r in res["single_action_results"]] == ["killed", "errored", "survived"]
    # 1 killed / (1 killed + 1 survived) = 0.5; errored excluded
    assert res["mutation_score"] == 0.5


def test_parallel_workers_isolate_dirs_run_ids_teardown_and_sort_results(tmp_path: Path):
    spec, pom = _write_pom_and_spec(tmp_path)
    teardown_ids: list[str] = []

    def fake_run(cmd, **kwargs):
        env = kwargs.get("env") or {}
        if kwargs.get("shell"):
            teardown_ids.append(env.get("ABLATION_RUN_ID", ""))
            return SimpleNamespace(returncode=0, stdout="cleaned", stderr="")
        return SimpleNamespace(returncode=1, stdout="Error: expect(locator).toBeVisible() failed", stderr="")

    with patch.object(action_ablation.subprocess, "run", side_effect=fake_run):
        res = action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
            setup_boundary_steps=2,
            ablation_workers=3,
            serialize_hooks=True,
            run_id_prefix="par",
            teardown_cmd="echo cleanup",
        )

    results = res["single_action_results"]
    assert len(results) == 3
    assert [r["step_index"] for r in results] == sorted(r["step_index"] for r in results)
    run_ids = [r["run_id"] for r in results]
    stage_roots = [r["stage_root"] for r in results]
    assert len(set(run_ids)) == 3
    assert len(set(stage_roots)) == 3
    assert all(r["teardown_ran"] for r in results)
    assert len(teardown_ids) == 3


def test_pr_diff_filter_direct_pom_unrelated_and_global_config(tmp_path: Path):
    tests_dir = tmp_path / "tests"
    pages_dir = tmp_path / "pages"
    tests_dir.mkdir()
    pages_dir.mkdir()

    spec_a = tests_dir / "orders.spec.ts"
    spec_b = tests_dir / "profile.spec.ts"
    pom_a = pages_dir / "ordersPage.ts"
    pom_a.write_text("export class OrdersPage {}\n", encoding="utf-8")
    spec_a.write_text("import { OrdersPage } from '../pages/ordersPage';\n", encoding="utf-8")
    spec_b.write_text("export const x = 1;\n", encoding="utf-8")

    # Direct spec match
    r1 = filter_specs_by_changed_files([spec_a, spec_b], ["tests/profile.spec.ts"], tmp_path)
    assert r1["selected_specs"] == [str(spec_b)]
    assert r1["run_all"] is False

    # Imported POM match
    r2 = filter_specs_by_changed_files([spec_a, spec_b], ["pages/ordersPage.ts"], tmp_path)
    assert r2["selected_specs"] == [str(spec_a)]
    assert r2["reasons"][str(spec_a)].startswith("imported_pom_changed:")

    # Unrelated file -> empty selected_specs
    r3 = filter_specs_by_changed_files([spec_a, spec_b], ["docs/README.md"], tmp_path)
    assert r3["selected_specs"] == []
    assert r3["run_all"] is False

    # Global config -> run_all True
    r4 = filter_specs_by_changed_files([spec_a, spec_b], ["playwright.config.ts"], tmp_path)
    assert r4["run_all"] is True
    assert len(r4["selected_specs"]) == 2
