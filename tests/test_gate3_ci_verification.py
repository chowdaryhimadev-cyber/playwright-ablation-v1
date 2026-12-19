import json
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jsonschema

from validators import action_ablation
from validators.pr_diff_filter import filter_specs_by_changed_files
from validators.report_exporters import (
    render_junit_xml,
    render_markdown_summary,
    render_sarif_json,
)

SARIF_SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "sarif-2.1.0.json"


def _load_sarif_schema() -> dict:
    assert SARIF_SCHEMA_PATH.exists(), f"Missing cached SARIF 2.1.0 schema at {SARIF_SCHEMA_PATH}"
    return json.loads(SARIF_SCHEMA_PATH.read_text(encoding="utf-8"))


def test_gate3_sarif_2_1_0_official_schema_validation_clean_and_findings():
    schema = _load_sarif_schema()

    clean_report = {
        "verdict": "KILLED",
        "spec_path": "tests/clean.spec.ts",
        "survived_mutations": [],
        "network_fatal_errors": [],
        "failure_triage": {},
    }
    clean_sarif = render_sarif_json(clean_report)
    jsonschema.validate(instance=clean_sarif, schema=schema)
    assert clean_sarif["runs"][0]["results"] == []

    findings_report = {
        "verdict": "SURVIVED",
        "spec_path": "tests/checkout.spec.ts",
        "survived_mutations": [
            {
                "mutation_id": "M2",
                "step_index": 2,
                "action_kind": "fill",
                "target_property": "couponInput",
                "action_role": "business_mutation",
                "line_number": 14,
            }
        ],
        "failure_triage": {
            "category": "locator_drift",
            "evidence_snippet": "strict mode violation: getByRole('button') resolved to 2 elements",
        },
        "network_fatal_errors": [
            {
                "method": "POST",
                "url": "https://app.example.test/api/orders",
                "status": 500,
                "origin_class": "same_origin",
                "reason": "same_origin_mutation_POST_500",
            }
        ],
    }
    findings_sarif = render_sarif_json(findings_report)
    jsonschema.validate(instance=findings_sarif, schema=schema)
    assert len(findings_sarif["runs"][0]["results"]) == 3


def test_gate3_junit_xml_failure_error_and_clean_killed_coupled_nodes():
    failing_report = {
        "single_action_results": [
            {"mutation_id": "M1", "step_index": 1, "action_kind": "click", "target_property": "a", "classification": "killed", "detailed_verdict": "KILLED_DIRECT"},
            {"mutation_id": "M2", "step_index": 2, "action_kind": "fill", "target_property": "b", "classification": "survived", "detailed_verdict": "SURVIVED"},
            {"mutation_id": "M3", "step_index": 3, "action_kind": "click", "target_property": "c", "classification": "errored", "detailed_verdict": "INFRA_ERROR", "error": "Page crashed"},
        ]
    }
    root_fail = ET.fromstring(render_junit_xml(failing_report))
    suite_fail = root_fail.find("testsuite")
    assert suite_fail is not None
    assert suite_fail.attrib["failures"] == "1"
    assert suite_fail.attrib["errors"] == "1"
    assert root_fail.find(".//failure[@type='SURVIVED_MUTATION']") is not None
    assert root_fail.find(".//error[@type='INFRA_ERROR']") is not None

    clean_report = {
        "single_action_results": [
            {"mutation_id": "M1", "step_index": 1, "action_kind": "click", "target_property": "a", "classification": "killed", "detailed_verdict": "KILLED_DIRECT"},
            {"mutation_id": "M2", "step_index": 2, "action_kind": "click", "target_property": "b", "classification": "killed", "detailed_verdict": "KILLED_COUPLED"},
        ]
    }
    root_clean = ET.fromstring(render_junit_xml(clean_report))
    suite_clean = root_clean.find("testsuite")
    assert suite_clean is not None
    assert suite_clean.attrib["failures"] == "0"
    assert suite_clean.attrib["errors"] == "0"
    sys_outs = [el.text or "" for el in root_clean.findall(".//system-out")]
    assert any("KILLED_COUPLED:" in t for t in sys_outs)


def test_gate3_teardown_on_failure_and_serialized_hooks_zero_overlap(tmp_path: Path):
    spec = tmp_path / "app.spec.ts"
    pom = tmp_path / "appPage.ts"
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('app', async ({ page }) => { await page.goto('/'); await expect(page.getByText('ok')).toBeVisible(); });\n",
        encoding="utf-8",
    )
    pom.write_text(
        "export class AppPage {\n"
        "  async executeWorkflow() {\n"
        "    await this.stepA.click();\n"
        "    await this.stepB.click();\n"
        "    await this.stepC.click();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    hook_log = tmp_path / "hooks.log"
    hook_script = tmp_path / "hook.py"
    hook_script.write_text(
        "import os, sys, time\n"
        "kind = sys.argv[1]\n"
        "log_path = sys.argv[2]\n"
        "rid = os.environ.get('ABLATION_RUN_ID', '')\n"
        "with open(log_path, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'ENTER {kind} {rid}\\n')\n"
        "time.sleep(0.08)\n"
        "with open(log_path, 'a', encoding='utf-8') as f:\n"
        "    f.write(f'EXIT {kind} {rid}\\n')\n",
        encoding="utf-8",
    )

    py = sys.executable
    setup_cmd = f'"{py}" "{hook_script}" setup "{hook_log}"'
    teardown_cmd = f'"{py}" "{hook_script}" teardown "{hook_log}"'

    real_run = action_ablation.subprocess.run

    def fake_pw_fail_real_hooks(cmd, **kwargs):
        if kwargs.get("shell"):
            return real_run(cmd, **kwargs)
        # Simulate Playwright failing/crashing on every worker
        return SimpleNamespace(returncode=1, stdout="Error: page crashed", stderr="")

    with patch.object(action_ablation.subprocess, "run", side_effect=fake_pw_fail_real_hooks):
        res = action_ablation.run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
            ablation_workers=2,
            serialize_hooks=True,
            run_id_prefix="ser",
            setup_cmd=setup_cmd,
            teardown_cmd=teardown_cmd,
        )

    assert len(res["single_action_results"]) == 3
    assert all(r["teardown_ran"] is True for r in res["single_action_results"])
    assert all(r["teardown_exit_code"] == 0 for r in res["single_action_results"])

    # Verify zero overlapping ENTER/EXIT across all hook executions
    lines = [l.strip() for l in hook_log.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 12  # 3 mutants * (setup enter/exit + teardown enter/exit)
    depth = 0
    for line in lines:
        if line.startswith("ENTER "):
            assert depth == 0, f"Hook overlap detected at line: {line}"
            depth += 1
        elif line.startswith("EXIT "):
            depth -= 1
            assert depth == 0


def test_gate3_flaky_retries_quarantine_and_pr_diff_summary_counts(tmp_path: Path):
    spec_a = tmp_path / "orders.spec.ts"
    spec_b = tmp_path / "settings.spec.ts"
    spec_a.write_text("export const a = 1;\n", encoding="utf-8")
    spec_b.write_text("export const b = 2;\n", encoding="utf-8")
    q_file = tmp_path / "quarantine.json"

    attempts = {"n": 0}

    def flaky_baseline(_spec, _env):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return {"passed": False, "stderr": "Error: expect(locator).toBeVisible() failed", "stdout": ""}
        return {"passed": True, "stderr": "", "stdout": "1 passed"}

    flaky_res = action_ablation.run_baseline_with_retries(
        spec_a,
        run_fn=flaky_baseline,
        flaky_retries=2,
        run_id_prefix="g3",
        quarantine_file=q_file,
    )
    assert flaky_res["passed"] is True
    assert flaky_res["flaky"] is True
    assert flaky_res["attempts"] == 2
    assert q_file.exists()
    q_data = json.loads(q_file.read_text(encoding="utf-8"))
    assert str(spec_a).replace("\\", "/") in q_data

    diff_res = filter_specs_by_changed_files([spec_a, spec_b], ["orders.spec.ts"], tmp_path)
    assert len(diff_res["selected_specs"]) == 1
    assert len(diff_res["skipped_specs"]) == 1

    md = render_markdown_summary(
        {
            "verdict": "KILLED",
            "flaky": True,
            "quarantined_specs": flaky_res["quarantined_specs"],
            "pr_diff_filter": diff_res,
        }
    )
    assert "PR-Diff Scope | `1` selected / `1` skipped" in md
    assert "Flaky Specs | `1`" in md
