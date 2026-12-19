import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from main_v5 import PipelineOrchestratorV5, validate_storage_state_file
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
from validators import action_ablation


def test_validate_storage_state_file_rejects_missing_and_invalid_and_accepts_valid(tmp_path: Path):
    missing = tmp_path / "missing.json"
    with pytest.raises(ValueError, match="not found"):
        validate_storage_state_file(missing)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid UTF-8 JSON"):
        validate_storage_state_file(bad_json)

    bad_schema = tmp_path / "empty.json"
    bad_schema.write_text(json.dumps({"unexpected": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="cookies.*origins"):
        validate_storage_state_file(bad_schema)

    valid = tmp_path / "auth.json"
    valid.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    assert validate_storage_state_file(valid) == valid.resolve()


def test_no_auth_and_storage_state_are_mutually_exclusive(tmp_path: Path):
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")

    with pytest.raises(ValueError, match="mutually exclusive"):
        PipelineOrchestratorV5(
            prd_path=None,
            base_url="https://example.test",
            workflow="Create a new project",
            use_auth=False,
            storage_state_path=auth_file,
        )


def test_ablation_uses_storage_state_boundary_without_regex_prefix(tmp_path: Path):
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"cookies": [{"name": "sid", "value": "1"}]}), encoding="utf-8")

    spec = tmp_path / "sample.spec.ts"
    pom = tmp_path / "samplePage.ts"
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('sample', async ({ page }) => {\n"
        "  await page.goto('/app');\n"
        "  await expect(page.getByText('Saved')).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )
    pom.write_text(
        "export class SamplePage {\n"
        "  async executeWorkflow() {\n"
        "    await this.usernameInput.fill('alice');\n"
        "    await this.loginBtn.click();\n"
        "    await this.saveBtn.click();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    seen_envs: list[dict[str, str]] = []

    def fake_run(cmd, **kwargs):
        seen_envs.append(dict(kwargs.get("env") or {}))
        return SimpleNamespace(returncode=1, stdout="Error: expect(locator).toBeVisible() failed", stderr="")

    with patch.object(action_ablation, "_find_login_prefix_end", side_effect=AssertionError("regex must not run")), \
         patch.object(action_ablation.subprocess, "run", side_effect=fake_run):
        res = action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            storage_state_path=auth_file,
            run_id_prefix="iso-test",
        )

    assert res["auth_boundary_mode"] == "storage_state"
    assert res["storage_state_used"] is True
    assert len(res["ablated_lines"]) == 3
    assert seen_envs[0]["PLAYWRIGHT_STORAGE_STATE"] == str(auth_file.resolve())


def test_distinct_ablation_run_ids_and_teardown_runs_in_finally_on_failure(tmp_path: Path):
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")

    spec = tmp_path / "flow.spec.ts"
    pom = tmp_path / "flowPage.ts"
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('flow', async ({ page }) => {\n"
        "  await page.goto('/app');\n"
        "  await expect(page.getByText('Done')).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )
    pom.write_text(
        "export class FlowPage {\n"
        "  async executeWorkflow() {\n"
        "    await this.navLink.click();\n"
        "    await this.saveBtn.click();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    pw_run_ids: list[str] = []
    hook_calls: list[tuple[str, str]] = []

    def fake_subprocess_run(cmd, **kwargs):
        env = kwargs.get("env") or {}
        if kwargs.get("shell"):
            hook_calls.append((str(cmd), env.get("ABLATION_RUN_ID", "")))
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        pw_run_ids.append(env.get("ABLATION_RUN_ID", ""))
        # Return non-zero on every Playwright call (still triggers teardown in finally)
        return SimpleNamespace(returncode=1, stdout="Error: expect(locator).toBeVisible() failed", stderr="")

    with patch.object(action_ablation.subprocess, "run", side_effect=fake_subprocess_run):
        res = action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            storage_state_path=auth_file,
            run_id_prefix="run42",
            setup_cmd="echo setup",
            teardown_cmd="echo teardown",
        )

    assert len(pw_run_ids) == 2
    assert len(set(pw_run_ids)) == 2
    assert pw_run_ids[0].startswith("run42-ablation-full_workflow")
    assert pw_run_ids[1].startswith("run42-ablation-business_action")
    assert res["setup_ran"] is True
    assert res["teardown_ran"] is True
    assert res["teardown_exit_code"] == 0
    assert [c[0] for c in hook_calls] == ["echo setup", "echo teardown", "echo setup", "echo teardown"]


def test_compiled_spec_emits_storage_state_from_test_plan_ir(tmp_path: Path):
    plan = TestPlanIR(
        module_name="projects",
        pom_class_name="ProjectsPage",
        pom_instance_name="projectsPage",
        test_title="Create project",
        base_url_fallback="/projects",
        storage_state_path="qa-artifacts/.auth/user.json",
        locators=[
            LocatorChainIR(property_name="createBtn", role="button", value="Create", match_mode=MatchMode.EXACT),
            LocatorChainIR(property_name="savedMsg", match_mode=MatchMode.TEXT_EXACT, value="Created"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                steps=[
                    ActionStepIR(
                        kind=ActionKind.CLICK,
                        target_property="createBtn",
                        action_role=ActionRole.BUSINESS_MUTATION,
                    )
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="/projects"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.OBSERVED_OUTCOME,
                    description="Verify Created message",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="savedMsg",
                ),
            ),
        ],
    )

    pom_out = tmp_path / "pages" / "projectsPage.ts"
    spec_out = tmp_path / "tests" / "projects.spec.ts"
    emit_test_plan_to_files(plan, str(pom_out), str(spec_out))
    spec_text = spec_out.read_text(encoding="utf-8")
    assert "test.use({ storageState:" in spec_text
    assert "PLAYWRIGHT_STORAGE_STATE" in spec_text
