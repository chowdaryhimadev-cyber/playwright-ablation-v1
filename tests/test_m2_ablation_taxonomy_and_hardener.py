"""Milestone 2 acceptance tests: CLI headers, dual-tier timeouts, failure taxonomy, exporters, volatile filter, and closed-loop 2x baseline hardener."""
from __future__ import annotations

import asyncio
import json
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import jsonschema
import pytest

from main_v5 import PipelineOrchestratorV5, parse_extra_http_headers
from schemas.test_plan_ir import is_volatile_assertion_text
from utils.ablation_hardener import classify_ablation_survivor, synthesize_step_diff_witnesses
from utils.pipeline_contracts import AblationGapClass, AblationHardeningContext
from validators.action_ablation import (
    STEP_K_MARKER,
    classify_single_action_outcome,
    compute_ablation_worker_timeout_ms,
    compute_per_action_timeout_ms,
    compute_whole_worker_subprocess_timeout_ms,
    run_action_ablation,
)
from validators.failure_triage import classify_failure
from validators.report_exporters import (
    render_junit_xml,
    render_markdown_summary,
    render_sarif_json,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_parse_extra_http_headers_cli_validation(tmp_path: Path):
    """parse_extra_http_headers parses inline JSON + file JSON and rejects malformed or CR/LF injection inputs."""
    assert parse_extra_http_headers('{"X-Audit-Run": "l25-cert", "X-Mode": "verify"}') == {
        "X-Audit-Run": "l25-cert",
        "X-Mode": "verify",
    }

    hdr_file = tmp_path / "headers.json"
    hdr_file.write_text(json.dumps({"Authorization": "Bearer token-123", "X-Env": "qa"}), encoding="utf-8")
    assert parse_extra_http_headers(str(hdr_file)) == {
        "Authorization": "Bearer token-123",
        "X-Env": "qa",
    }

    for bad in (
        "",
        "{bad json",
        '["not", "a", "dict"]',
        '{"X-Count": 42}',
        '{"": "empty-key"}',
        '{"X-Inject": "ok\\r\\nEvil: 1"}',
        str(tmp_path / "does_not_exist.json"),
    ):
        with pytest.raises(ValueError):
            parse_extra_http_headers(bad)


def test_dual_tier_timeouts_and_legacy_gate2_compatibility(tmp_path: Path, monkeypatch):
    """Dual-tier M2 timeouts scale per-action [5s, 20s] and whole-worker [15s, 60s] without breaking Gate 2 legacy defaults."""
    assert compute_per_action_timeout_ms(None) == 8000
    assert compute_per_action_timeout_ms(1000) == 5000
    assert compute_per_action_timeout_ms(2000) == 6000
    assert compute_per_action_timeout_ms(10000) == 20000

    assert compute_whole_worker_subprocess_timeout_ms(None) == 30000
    assert compute_whole_worker_subprocess_timeout_ms(4000) == 15000
    assert compute_whole_worker_subprocess_timeout_ms(20000) == 50000
    assert compute_whole_worker_subprocess_timeout_ms(40000) == 60000

    # Gate 2 legacy formula preserved untouched
    assert compute_ablation_worker_timeout_ms(None) == 6000
    assert compute_ablation_worker_timeout_ms(500) == 3000
    assert compute_ablation_worker_timeout_ms(5000) == 8000

    spec_p = tmp_path / "flow.spec.ts"
    spec_p.write_text(
        'import { test, expect } from "@playwright/test";\n'
        'test("t", async ({ page }) => {\n'
        '  await page.getByRole("button", { name: "Save" }).click();\n'
        '  await expect(page.getByText("Saved")).toBeVisible();\n'
        "});\n",
        encoding="utf-8",
    )

    captured_calls: list[dict] = []

    def _fake_subproc_run(cmd, **kwargs):
        cfg_file = next(
            (Path(arg.split("=", 1)[1]) for arg in cmd if isinstance(arg, str) and arg.startswith("--config=")),
            None,
        )
        cfg_text = cfg_file.read_text(encoding="utf-8") if cfg_file and cfg_file.exists() else ""
        captured_calls.append({"timeout": kwargs.get("timeout"), "cfg_text": cfg_text})
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout=f"{STEP_K_MARKER}\nError: expect(locator).toBeVisible() failed",
            stderr="",
        )

    monkeypatch.setattr("validators.action_ablation.subprocess.run", _fake_subproc_run)

    # M2 dual-tier invocation with baseline_total_ms=20000, baseline_step_ms=2000 -> actionTimeout=6000, subproc >= 60s (bypasses legacy 45s cap)
    res_m2 = run_action_ablation(
        spec_p,
        normal_passed=True,
        timeout_seconds=45,
        ablation_mode="single_action",
        baseline_step_ms=2000,
        baseline_total_ms=20000,
    )
    assert res_m2["verdict"] == "KILLED"
    assert len(captured_calls) == 1
    assert "actionTimeout: 6000" in captured_calls[0]["cfg_text"]
    assert "timeout: 50000" in captured_calls[0]["cfg_text"]
    assert captured_calls[0]["timeout"] >= 60

    # Legacy invocation without baseline_total_ms keeps legacy timeout_seconds=45 clamp
    captured_calls.clear()
    run_action_ablation(
        spec_p,
        normal_passed=True,
        timeout_seconds=45,
        ablation_mode="single_action",
        baseline_step_ms=2000,
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["timeout"] <= 45


def test_failure_taxonomy_app_regression_vs_infra_error_and_exporters():
    """Same-origin 5xx during/after mutation classifies as APP_REGRESSION (never INFRA_ERROR) and exports valid SARIF/JUnit/MD."""
    # 1. Same-origin 5xx during/after user mutation -> APP_REGRESSION
    cls_500, det_500 = classify_single_action_outcome(
        1,
        f"{STEP_K_MARKER}\nlocator.click: Timeout 5000ms exceeded",
        normal_passed=True,
        network_events=[
            {"method": "POST", "url": "https://app.example.test/api/invoices", "status": 500, "origin_class": "same_origin", "after_step_k": True}
        ],
        base_origin="https://app.example.test",
    )
    assert (cls_500, det_500) == ("app_regression", "APP_REGRESSION")

    cls_marker, det_marker = classify_single_action_outcome(
        1,
        f"{STEP_K_MARKER}\n[QA_APP_REGRESSION_5XX] POST /api/save -> 502",
        normal_passed=True,
    )
    assert (cls_marker, det_marker) == ("app_regression", "APP_REGRESSION")

    # 2. INFRA_ERROR triggers: 429, CAPTCHA/bot-wall, unreachable DNS, pre-step-k 401/403
    assert classify_single_action_outcome(1, "HTTP 429 Too Many Requests", normal_passed=True) == ("errored", "INFRA_ERROR")
    assert classify_single_action_outcome(1, "Cloudflare verify you are human captcha", normal_passed=True) == ("errored", "INFRA_ERROR")
    assert classify_single_action_outcome(1, "Error: page.goto: net::ERR_NAME_NOT_RESOLVED", normal_passed=True) == ("errored", "INFRA_ERROR")
    assert classify_single_action_outcome(
        1,
        "Auth failed",
        normal_passed=True,
        network_events=[
            {"method": "GET", "url": "https://app.example.test/api/me", "status": 401, "origin_class": "same_origin", "after_step_k": False}
        ],
        base_origin="https://app.example.test",
    ) == ("errored", "INFRA_ERROR")

    # Negative-auth assertion failure after step k must NOT be masked as INFRA_ERROR
    assert classify_single_action_outcome(
        1,
        f"{STEP_K_MARKER}\nError: expect(locator).toContainText('Invalid credentials') failed",
        normal_passed=True,
        network_events=[
            {"method": "POST", "url": "https://app.example.test/api/login", "status": 401, "origin_class": "same_origin", "after_step_k": True}
        ],
        base_origin="https://app.example.test",
    ) == ("killed", "KILLED_DIRECT")

    # Legacy Gate 2 uncontextualized 503 string remains INFRA_ERROR
    assert classify_single_action_outcome(1, "HTTP 503 Service Unavailable waiting for locator", normal_passed=True) == (
        "errored",
        "INFRA_ERROR",
    )

    # 3. failure_triage.classify_failure classifies same-origin 5xx regression cleanly
    triage_5xx = classify_failure("Backend HTTP 5xx regression detected: POST /api/orders -> 500", "")
    assert triage_5xx["category"] == "app_regression"
    triage_net = classify_failure(
        "",
        "",
        network_fatal_errors=[
            {"method": "POST", "url": "https://app.example.test/api/orders", "status": 502, "origin_class": "same_origin", "after_step_k": True}
        ],
    )
    assert triage_net["category"] == "app_regression"

    # 4. Exporters: Markdown, JUnit XML, and SARIF 2.1.0 schema validation
    report = {
        "verdict": "APP_REGRESSION",
        "mutation_score": 0.8,
        "pre_hardening_score": 0.5,
        "post_hardening_score": 0.8,
        "killed_direct_count": 2,
        "killed_coupled_count": 2,
        "survived_count": 0,
        "infra_error_count": 0,
        "app_regression_count": 1,
        "CAP_REACHED": False,
        "BUDGET_EXCEEDED": False,
        "spec_path": "output/tests/orders.spec.ts",
        "single_action_results": [
            {
                "mutation_id": "M1",
                "step_index": 1,
                "action_kind": "click",
                "target_property": "submitOrderButton",
                "classification": "app_regression",
                "detailed_verdict": "APP_REGRESSION",
                "error": "POST /api/orders -> 500",
                "line_number": 12,
            }
        ],
    }

    md = render_markdown_summary(report)
    for token in (
        "Pre-Hardening Score",
        "50.00%",
        "Post-Hardening Score",
        "80.00%",
        "KILLED_DIRECT",
        "KILLED_COUPLED",
        "SURVIVED",
        "INFRA_ERROR",
        "APP_REGRESSION",
        "CAP_REACHED",
        "BUDGET_EXCEEDED",
    ):
        assert token in md

    junit_str = render_junit_xml(report)
    root = ET.fromstring(junit_str)
    suite = root.find("testsuite")
    assert suite is not None
    assert suite.attrib["failures"] == "1"
    assert suite.attrib["errors"] == "0"
    assert root.find(".//failure[@type='APP_REGRESSION']") is not None
    assert root.find(".//error[@type='INFRA_ERROR']") is None
    assert root.find(".//property[@name='pre_hardening_score']") is not None
    assert root.find(".//property[@name='post_hardening_score']") is not None

    sarif = render_sarif_json(report)
    schema = json.loads((REPO_ROOT / "tests" / "schemas" / "sarif-2.1.0.json").read_text(encoding="utf-8"))
    jsonschema.validate(instance=sarif, schema=schema)
    rule_ids = [r["ruleId"] for r in sarif["runs"][0]["results"]]
    assert "ABLATION-APP-REGRESSION" in rule_ids


def test_volatile_filter_step_witnesses_and_closed_loop_2x_baseline_rollback(tmp_path: Path, monkeypatch):
    """Volatile filter rejects timestamps/ISO dates/UUIDs/session IDs; hardener enforces AST + 2x baseline pass with rollback and max 2 attempts."""
    # 1. Volatile assertion filter
    for vol in (
        "Updated at 14:32:05",
        "Last sync 09:15 AM",
        "Created 2026-12-19",
        "Timestamp 2026-12-19T14:32:05Z",
        "ID 550e8400-e29b-41d4-a716-446655440000",
        "session_id=abc123def456",
        "request-9876543210ab",
    ):
        assert is_volatile_assertion_text(vol), f"Expected volatile text to be rejected: {vol!r}"

    for stable in ("INV-102", "TKT-201", "1 selected", "Team Flight", "Approved"):
        assert not is_volatile_assertion_text(stable), f"False positive volatile rejection on: {stable!r}"

    # 2. Step-scoped witness extraction filters volatile deltas while keeping non-volatile ones
    compact_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 1,
                "step_index": 1,
                "action": "click",
                "target": {"role": "checkbox", "name": "Select row"},
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": '- main:\n  - status "0 selected"',
                "after_snapshot": '- main:\n  - status "1 selected"\n  - text: Updated 2026-12-19T10:12:00Z',
                "before_control_states": [
                    {"key": "cb1", "role": "checkbox", "accessible_name": "Select row", "checked": False, "aria_checked": "false"}
                ],
                "after_control_states": [
                    {"key": "cb1", "role": "checkbox", "accessible_name": "Select row", "checked": True, "aria_checked": "true"}
                ],
                "rendered_text_delta": {"removed": [], "added": ["1 selected", "550e8400-e29b-41d4-a716-446655440000"]},
            }
        ],
    }
    witnesses = synthesize_step_diff_witnesses(
        [{"mutation_id": "M1", "step_index": 1, "action_kind": "click", "target_property": "selectRowCheckbox"}],
        compact_trace,
    )
    assert witnesses
    assert all(w.step_index == 1 for w in witnesses)
    assert all(not is_volatile_assertion_text(w.expected_value) for w in witnesses)
    assert any(w.kind == "to_be_checked" or w.expected_value == "1 selected" for w in witnesses)

    # 3. Bounded attempt cap (max_attempts=2)
    ctx_a1 = classify_ablation_survivor(
        {"verdict": "SURVIVED", "survived_mutations": [{"step_index": 1, "target_property": "selectRowCheckbox"}]},
        initial_snapshot='- status "0 selected"',
        final_snapshot='- status "1 selected"',
        attempt=1,
        compact_trace=compact_trace,
    )
    assert ctx_a1.gap_class == AblationGapClass.ASSERTION_GAP
    assert ctx_a1.can_harden is True
    assert AblationHardeningContext(gap_class=AblationGapClass.ASSERTION_GAP, appeared_texts=("1 selected",), attempt=2, max_attempts=2).can_harden is True
    assert AblationHardeningContext(gap_class=AblationGapClass.ASSERTION_GAP, appeared_texts=("1 selected",), attempt=3, max_attempts=2).can_harden is False

    # 4. Closed-loop hardener rollback on 2nd baseline pass failure + max-2-attempt bound
    from schemas import AstValidationModel, GenerationBindingModel, TestExecutionResultsModel

    class _DummyContract:
        def __init__(self, dom_obs: dict):
            self.dom_observation = dom_obs
            self.ast_validation = AstValidationModel(exit_code=0, passed=True, attempts=1, timestamp="2026-12-19T00:00:00Z")
            self.generation_binding = GenerationBindingModel(
                input_sha256="0" * 64,
                pom_sha256="0" * 64,
                spec_sha256="0" * 64,
            )
            self.test_results = None
            self.status = "PASSED"
            self.execute = type("_Exec", (), {"status": "complete"})()
            self.saved_count = 0

        def save(self):
            self.saved_count += 1

    def _make_orch(base_dir: Path) -> tuple[PipelineOrchestratorV5, Path, Path, Path, _DummyContract]:
        pom_p = base_dir / "pages" / "HomePage.ts"
        spec_p = base_dir / "tests" / "home.spec.ts"
        ir_p = base_dir / "ir" / "home.test_plan_ir.json"
        pom_p.parent.mkdir(parents=True, exist_ok=True)
        spec_p.parent.mkdir(parents=True, exist_ok=True)
        ir_p.parent.mkdir(parents=True, exist_ok=True)
        pom_p.write_text("// ORIGINAL POM\n", encoding="utf-8")
        spec_p.write_text("// ORIGINAL SPEC\n", encoding="utf-8")
        ir_p.write_text('{"original": true}', encoding="utf-8")

        orch = PipelineOrchestratorV5.__new__(PipelineOrchestratorV5)
        orch.base_url = "https://app.example.test/invoices"
        orch.run_id = "0" * 32
        orch.run_id_prefix = "test"
        orch.run_artifacts = base_dir
        orch.use_auth = False
        orch.headless = True
        orch.setup_cmd = None
        orch.teardown_cmd = None
        orch.ablation_mode = "single_action"
        orch.max_mutations = 6
        orch.ablation_workers = 1
        orch.serialize_hooks = False
        orch.budget_tracker = None
        orch.pr_diff_filter_result = None
        orch.min_mutation_score = None
        orch.report_md = None
        orch.report_junit = None
        orch.report_sarif = None
        orch.extra_http_headers = None
        orch._executed_results = {}
        orch._cleanup_plans = {}

        obs = {
            "status": "observed",
            "initial_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - status "0 selected"\n  - checkbox "Select row" [ref=e1]',
            "snapshots": [
                'Page URL: https://app.example.test/invoices\n- main:\n  - status "1 selected"\n  - checkbox "Select row" [checked] [ref=e1]'
            ],
            "actions": [
                {
                    "sequence": 0,
                    "action": {"action": "click", "target_id": 0, "reason": "Select row"},
                    "target": {"role": "checkbox", "name": "Select row", "ref": "e1"},
                    "before_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - status "0 selected"\n  - checkbox "Select row" [ref=e1]',
                    "after_snapshot": 'Page URL: https://app.example.test/invoices\n- main:\n  - status "1 selected"\n  - checkbox "Select row" [checked] [ref=e1]',
                    "before_url": "https://app.example.test/invoices",
                    "after_url": "https://app.example.test/invoices",
                    "observed_at": "2026-12-19T00:00:00Z",
                    "before_control_states": [
                        {"key": "cb1", "tag": "input", "role": "checkbox", "accessible_name": "Select row", "checked": False}
                    ],
                    "after_control_states": [
                        {"key": "cb1", "tag": "input", "role": "checkbox", "accessible_name": "Select row", "checked": True}
                    ],
                }
            ],
            "outcome_tracker": {"outcomes": [{"outcome_id": "O1", "requested": "Select row"}]},
        }
        contract = _DummyContract({"workflow_observations": obs})
        return orch, pom_p, spec_p, ir_p, contract

    # Case A: 2nd baseline pass fails -> backups restored & ablation NOT re-run
    orch_a, pom_a, spec_a, ir_a, contract_a = _make_orch(tmp_path / "case_a")
    monkeypatch.setattr("engine.pipeline_context.PipelineContext.load", lambda _m: None)
    monkeypatch.setattr("utils.ir_compiler.compile_trace_to_test_plan_ir", lambda **kw: type("_IR", (), {"model_dump_json": lambda self, indent=2: '{"hardened": true}'})())

    def _fake_emit(_ir, pom_out, spec_out):
        Path(pom_out).write_text("// HARDENED POM\n", encoding="utf-8")
        Path(spec_out).write_text("// HARDENED SPEC\n", encoding="utf-8")

    monkeypatch.setattr("utils.ir_compiler.emit_test_plan_to_files", _fake_emit)

    async def _fake_ast_ok(*args, **kwargs):
        return 0, "OK"

    monkeypatch.setattr("agents.surgeon_unified.run_ast_validator_async", _fake_ast_ok)

    exec_calls_a = {"n": 0}

    async def _fake_exec_flaky(*args, **kwargs):
        exec_calls_a["n"] += 1
        passed = exec_calls_a["n"] == 1
        return {
            "home": TestExecutionResultsModel(
                run_id="0" * 32,
                passed=passed,
                exit_code=0 if passed else 1,
                test_count=1,
                fail_count=0 if passed else 1,
                assertions_executed=1 if passed else 0,
            )
        }

    monkeypatch.setattr("engine.playwright_runner.execute_suite", _fake_exec_flaky)
    ab_rerun_calls_a = {"n": 0}
    monkeypatch.setattr(
        "validators.action_ablation.run_action_ablation",
        lambda *args, **kwargs: (ab_rerun_calls_a.__setitem__("n", ab_rerun_calls_a["n"] + 1) or {}),
    )

    init_ab = {
        "verdict": "SURVIVED",
        "mutation_score": 0.0,
        "survived_count": 1,
        "survived_mutations": [{"mutation_id": "M1", "step_index": 0, "action_kind": "click", "target_property": "selectRowCheckbox"}],
    }
    res_a, _ = asyncio.run(
        orch_a._run_closed_loop_ablation_hardening(
            suite="core",
            check_id="home",
            contract=contract_a,
            result=TestExecutionResultsModel(run_id="0" * 32, passed=True, test_count=1, assertions_executed=1),
            spec_p=spec_a,
            pom_p=pom_a,
            ir_path=ir_a,
            ab_res=dict(init_ab),
            pre_hardening_score=0.0,
            baseline_step_ms=500.0,
            baseline_elapsed_ms=2000.0,
            cleanup_fixtures={},
            eff_ss=None,
            plan=None,
        )
    )
    assert exec_calls_a["n"] == 2
    assert ab_rerun_calls_a["n"] == 0, "Ablation must NOT run when 2nd consecutive baseline fails"
    assert res_a["baseline_verified_consecutive_passes"] == 1
    assert pom_a.read_text(encoding="utf-8") == "// ORIGINAL POM\n"
    assert spec_a.read_text(encoding="utf-8") == "// ORIGINAL SPEC\n"
    assert ir_a.read_text(encoding="utf-8") == '{"original": true}'

    # Case B: AST + 2 consecutive baseline passes -> ablation runs, capped at 2 attempts, records pre/post scores
    orch_b, pom_b, spec_b, ir_b, contract_b = _make_orch(tmp_path / "case_b")

    async def _fake_exec_clean(*args, **kwargs):
        return {
            "home": TestExecutionResultsModel(
                run_id="0" * 32,
                passed=True,
                exit_code=0,
                test_count=1,
                fail_count=0,
                assertions_executed=2,
            )
        }

    monkeypatch.setattr("engine.playwright_runner.execute_suite", _fake_exec_clean)
    ab_rerun_calls_b = {"n": 0}

    def _fake_ab_rerun(*args, **kwargs):
        ab_rerun_calls_b["n"] += 1
        return {
            "verdict": "SURVIVED",
            "mutation_score": 0.5,
            "survived_count": 1,
            "survived_mutations": [{"mutation_id": "M1", "step_index": 0, "action_kind": "click", "target_property": "selectRowCheckbox"}],
        }

    monkeypatch.setattr("validators.action_ablation.run_action_ablation", _fake_ab_rerun)
    res_b, _ = asyncio.run(
        orch_b._run_closed_loop_ablation_hardening(
            suite="core",
            check_id="home",
            contract=contract_b,
            result=TestExecutionResultsModel(run_id="0" * 32, passed=True, test_count=1, assertions_executed=1),
            spec_p=spec_b,
            pom_p=pom_b,
            ir_path=ir_b,
            ab_res=dict(init_ab),
            pre_hardening_score=0.0,
            baseline_step_ms=500.0,
            baseline_elapsed_ms=2000.0,
            cleanup_fixtures={},
            eff_ss=None,
            plan=None,
        )
    )
    assert ab_rerun_calls_b["n"] == 2
    assert res_b["hardening_attempts"] == 2
    assert res_b["baseline_verified_consecutive_passes"] == 2
    assert res_b["pre_hardening_score"] == 0.0
    assert res_b["post_hardening_score"] == 0.5
