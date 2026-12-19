import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from validators import action_ablation
from validators.failure_triage import classify_failure, suggest_locator_candidates


def test_classify_failure_distinguishes_all_five_categories():
    assert classify_failure("", "AUTH_SESSION_EXPIRED: redirected to /login")["category"] == "auth_expired"
    assert classify_failure("", "", auth_state="expired")["category"] == "auth_expired"
    assert classify_failure("Error: strict mode violation: getByRole('button') resolved to 2 elements", "")["category"] == "locator_drift"
    assert classify_failure(
        "",
        "",
        network_fatal_errors=[{"method": "POST", "url": "https://app.test/api/items", "status": 500, "origin_class": "same_origin"}],
    )["category"] == "network_fatal"
    assert classify_failure("Error: expect(locator).toHaveText('Saved') failed\nExpected: 'Saved'\nReceived: 'Draft'", "")["category"] == "assertion_regression"
    assert classify_failure("", "browserType.launch: Executable doesn't exist")["category"] == "infra_timeout"
    assert classify_failure("", "", setup_exit_code=1)["category"] == "infra_timeout"


def test_bounded_retry_marks_flaky_and_persists_quarantine_ledger(tmp_path: Path):
    spec = tmp_path / "billing.spec.ts"
    spec.write_text("test('billing', async () => {});\n", encoding="utf-8")
    q_file = tmp_path / "quarantine.json"

    calls = {"n": 0}

    def fake_baseline(_spec, env):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"passed": False, "stderr": "Error: expect(locator).toBeVisible() failed", "stdout": ""}
        return {"passed": True, "stderr": "", "stdout": "1 passed"}

    res = action_ablation.run_baseline_with_retries(
        spec,
        run_fn=fake_baseline,
        flaky_retries=2,
        run_id_prefix="flk",
        quarantine_file=q_file,
    )
    assert res["passed"] is True
    assert res["flaky"] is True
    assert res["attempts"] == 2
    assert res["first_failure_category"] == "assertion_regression"
    assert len(res["quarantined_specs"]) == 1

    ledger = json.loads(q_file.read_text(encoding="utf-8"))
    key = str(spec).replace("\\", "/")
    assert ledger[key]["flaky_count"] == 1
    assert ledger[key]["failure_category"] == "assertion_regression"


def test_suggest_locator_candidates_ranks_matches_without_modifying_spec(tmp_path: Path):
    spec = tmp_path / "form.spec.ts"
    original = "await page.getByRole('button', { name: 'Save Changes' }).click();\n"
    spec.write_text(original, encoding="utf-8")

    snapshot = (
        '- heading "Settings" [ref=e1]\n'
        '- button "Save Profile Changes" [ref=e2]\n'
        '- button "Cancel" [ref=e3]\n'
        '- button "Save Draft" [ref=e4]\n'
    )
    suggestions = suggest_locator_candidates("Save Changes", snapshot)
    assert 1 <= len(suggestions) <= 3
    assert suggestions[0]["name"] == "Save Profile Changes"
    assert "getByRole('button'" in suggestions[0]["suggested_locator"]
    assert spec.read_text(encoding="utf-8") == original


def test_single_action_infra_timeout_is_not_retried_as_flaky(tmp_path: Path):
    spec = tmp_path / "single.spec.ts"
    pom = tmp_path / "singlePage.ts"
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('t', async ({ page }) => { await page.goto('/'); await expect(page.getByText('ok')).toBeVisible(); });\n",
        encoding="utf-8",
    )
    pom.write_text(
        "export class SinglePage {\n"
        "  async executeWorkflow() {\n"
        "    await this.saveBtn.click();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    call_count = {"n": 0}

    def exploding_timeout(cmd, **kwargs):
        call_count["n"] += 1
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    with patch.object(action_ablation.subprocess, "run", side_effect=exploding_timeout):
        res = action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
        )

    assert call_count["n"] == 1
    assert res["single_action_results"][0]["classification"] == "errored"
    assert res["mutation_score"] is None
