import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from validators.action_ablation import ablate_workflow_actions, run_action_ablation


def test_ablate_workflow_actions_preserves_login_prefix_and_goto():
    pom = """import { Locator, Page } from '@playwright/test';
export class SamplePage {
  readonly usernameTextbox: Locator;
  readonly passwordTextbox: Locator;
  readonly loginButton: Locator;
  readonly actionButton: Locator;
  constructor(page: Page) {}
  public async executeWorkflow(): Promise<void> {
    await this.usernameTextbox.fill(process.env.TEST_USERNAME || "");
    await this.passwordTextbox.fill(process.env.TEST_PASSWORD || "");
    await this.loginButton.click();
    await this.actionButton.click();
  }
}
"""
    spec = """import { test, expect } from '@playwright/test';
import { SamplePage } from '../pages/samplePage';
test('sample', async ({ page }) => {
  const samplePage = new SamplePage(page);
  await page.goto(process.env.BASE_URL || 'https://example.com');
  await samplePage.executeWorkflow();
  await expect(samplePage.actionButton).toBeVisible();
});
"""
    ablated_pom, ablated_spec, ablated_lines = ablate_workflow_actions(pom, spec)
    assert 'await this.usernameTextbox.fill(process.env.TEST_USERNAME || "");' in ablated_pom
    assert 'await this.loginButton.click();' in ablated_pom
    assert '// [ABLATED] await this.actionButton.click();' in ablated_pom
    assert 'await page.goto(process.env.BASE_URL' in ablated_spec
    assert ablated_lines == ["await this.actionButton.click();"]


def test_action_ablation_kills_non_vacuous_assertion_offline(tmp_path: Path):
    spec_file = tmp_path / "non_vacuous.spec.ts"
    spec_file.write_text(
        """import { test, expect } from '@playwright/test';
test('non-vacuous state change is KILLED when action is ablated', async ({ page }) => {
  await page.setContent('<button id="inc" onclick="document.getElementById(\\'cnt\\').textContent = \\'1\\'">Inc</button><span id="cnt">0</span>');
  await page.locator('#inc').click();
  await expect(page.locator('#cnt')).toHaveText('1');
});
""",
        encoding="utf-8",
    )
    res = run_action_ablation(spec_file, normal_passed=True, timeout_seconds=45)
    assert res["verdict"] == "KILLED", f"Expected KILLED, got {res}"
    assert res["ablated_run"] == "FAIL"


def test_action_ablation_detects_vacuous_survived_assertion_offline(tmp_path: Path):
    spec_file = tmp_path / "vacuous.spec.ts"
    spec_file.write_text(
        """import { test, expect } from '@playwright/test';
test('vacuous static visibility SURVIVES when action is ablated', async ({ page }) => {
  await page.setContent('<button id="inc" onclick="document.getElementById(\\'cnt\\').textContent = \\'1\\'">Inc</button><span id="cnt">0</span>');
  await page.locator('#inc').click();
  await expect(page.locator('#inc')).toBeVisible();
});
""",
        encoding="utf-8",
    )
    res = run_action_ablation(spec_file, normal_passed=True, timeout_seconds=45)
    assert res["verdict"] == "SURVIVED", f"Expected SURVIVED, got {res}"
    assert res["ablated_run"] == "PASS"



def test_action_ablation_timeout_returns_error_not_killed(tmp_path: Path, monkeypatch):
    import subprocess
    import validators.action_ablation as aa

    spec_file = tmp_path / "timeout_case.spec.ts"
    spec_file.write_text(
        """import { test, expect } from '@playwright/test';
test('timeout during ablated run fails closed as ERROR', async ({ page }) => {
  await page.goto('https://example.com');
  await page.locator('#submit').click();
  await expect(page.locator('#done')).toBeVisible();
});
""",
        encoding="utf-8",
    )

    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0] if args else "npx", timeout=1)

    monkeypatch.setattr(aa.subprocess, "run", _raise_timeout)
    res = run_action_ablation(spec_file, normal_passed=True, timeout_seconds=1)
    assert res["verdict"] == "ERROR", f"Expected fail-closed ERROR on TimeoutExpired, got {res}"
    assert res["verdict"] != "KILLED"
    assert res["returncode"] == 124


def test_action_ablation_browser_launch_error_returns_error_not_killed(tmp_path: Path, monkeypatch):
    import subprocess
    import validators.action_ablation as aa

    spec_file = tmp_path / "launch_err_case.spec.ts"
    spec_file.write_text(
        """import { test, expect } from '@playwright/test';
test('browser launch failure fails closed as ERROR', async ({ page }) => {
  await page.goto('https://example.com');
  await page.locator('#submit').click();
  await expect(page.locator('#done')).toBeVisible();
});
""",
        encoding="utf-8",
    )

    def _fake_launch_failure(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0] if args else "npx",
            returncode=1,
            stdout="",
            stderr="Error: browserType.launch: Executable doesn't exist at /ms-playwright/chromium/chrome",
        )

    monkeypatch.setattr(aa.subprocess, "run", _fake_launch_failure)
    res = run_action_ablation(spec_file, normal_passed=True, timeout_seconds=10)
    assert res["verdict"] == "ERROR", f"Expected fail-closed ERROR on launch failure, got {res}"
    assert res["verdict"] != "KILLED"
    assert res["ablated_run"] == "ERROR (INFRA_FAILURE)"
    assert res["returncode"] == 1
