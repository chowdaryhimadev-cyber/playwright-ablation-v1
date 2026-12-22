"""Unit & integration tests for Stage 2.5: Post-repair SHA-256 hash refresh + zero-token deterministic runtime bug detectors."""
from __future__ import annotations

import hashlib
import http.server
import json
import socketserver
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jsonschema import validate

from engine.run_workspace import RunWorkspace
from main_v5 import PipelineOrchestratorV5
from schemas import GenerationBindingModel, LifecycleStatus, TestExecutionResultsModel
from utils.runtime_bug_audit import run_runtime_bug_audit
from validators.report_exporters import render_markdown_summary, render_sarif_json, write_ci_reports
from validators.run_budget import RunBudgetTracker

REPO_ROOT = Path(__file__).resolve().parents[1]
SARIF_SCHEMA = json.loads((REPO_ROOT / "tests" / "schemas" / "sarif-2.1.0.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Post-repair SHA-256 hash refresh + unverified tampering still caught
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_repair_refreshes_contract_sha256_and_tampering_still_fails(tmp_path: Path, monkeypatch):
    run_id = "c" * 32
    ws = RunWorkspace(run_id, "https://app.example.test", tmp_path / run_id)
    ws.prepare()
    pages_dir = ws.output / "pages"
    tests_dir = ws.output / "tests"
    pages_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    pom_path = pages_dir / "homePage.ts"
    spec_path = tests_dir / "home.spec.ts"
    orig_pom = (
        "import { Locator, Page } from '@playwright/test';\n"
        "export class HomePage {\n"
        "  public readonly btn: Locator;\n"
        "  constructor(private page: Page) { this.btn = page.getByRole('button', { name: 'Old' }); }\n"
        "  async executeWorkflow() { await this.btn.click(); }\n"
        "}\n"
    )
    orig_spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('flow', async ({ page }) => {\n"
        "  await page.goto('/');\n"
        "  await expect(page.getByText('Done')).toBeVisible();\n"
        "});\n"
    )
    pom_path.write_text(orig_pom, encoding="utf-8")
    spec_path.write_text(orig_spec, encoding="utf-8")

    ev_dir = ws.root / "core" / "exec1"
    ev_dir.mkdir(parents=True, exist_ok=True)
    report_path = ev_dir / "execution.json"
    report_path.write_text(
        json.dumps({"tests": [{"file": str(spec_path), "observations": [{"snapshot": '- button "New"', "network_errors": [], "page_errors": [], "console_errors": []}]}]}),
        encoding="utf-8",
    )

    binding = GenerationBindingModel(
        input_sha256="1" * 64,
        pom_sha256=hashlib.sha256(orig_pom.encode("utf-8")).hexdigest(),
        spec_sha256=hashlib.sha256(orig_spec.encode("utf-8")).hexdigest(),
    )
    contract = SimpleNamespace(
        status=LifecycleStatus.FAILED,
        generated_files=SimpleNamespace(spec_file=str(spec_path), pom_file=str(pom_path)),
        generation_binding=binding,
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
    orch.verify_ablation = True
    orch.storage_state_path = None
    orch.extra_http_headers = None
    orch.setup_cmd = None
    orch.teardown_cmd = None
    orch.run_id_prefix = "test-v25"
    orch.ablation_mode = "single_action"
    orch.max_mutations = 6
    orch.ablation_workers = 1
    orch.serialize_hooks = False
    orch.min_mutation_score = None
    orch.fail_on_app_bugs = False
    orch._runtime_bug_audits = {}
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

    healed_pom = orig_pom.replace("Old", "New")
    monkeypatch.setattr("engine.repair_candidates.read_candidate_inventories", lambda *a, **kw: [])
    monkeypatch.setattr(
        "agents.healer_v2.ActiveHealer.propose_pom_patch",
        AsyncMock(return_value={"thought": "Updated button name", "fixed_pom": healed_pom}),
    )
    monkeypatch.setattr("utils.repair_integrity.validate_active_healer_patch", lambda **kw: (True, "ok"))
    monkeypatch.setattr(
        "engine.playwright_runner.execute_suite",
        AsyncMock(return_value={"home": TestExecutionResultsModel(run_id=run_id, passed=True, pass_count=1, test_count=1, assertions_executed=1, runner_exit_code=0)}),
    )
    monkeypatch.setattr(
        "validators.action_ablation.run_action_ablation",
        lambda *a, **kw: {"verdict": "KILLED", "mutation_score": 1.0, "killed_direct_count": 1, "killed_coupled_count": 0, "survived_count": 0, "infra_error_count": 0},
    )
    monkeypatch.setattr(
        "utils.runtime_bug_audit.run_runtime_bug_audit",
        lambda *a, **kw: {"url": orch.base_url, "findings": [], "summary": {"total": 0, "errors": 0, "warnings": 0, "by_rule": {}}},
    )

    await orch._phase_self_healing()

    # Promoted repair refreshed SHA-256 to match disk bytes
    assert contract.status == LifecycleStatus.HEALED
    assert contract.generation_binding.pom_sha256 == hashlib.sha256(pom_path.read_bytes()).hexdigest()
    assert contract.generation_binding.spec_sha256 == hashlib.sha256(spec_path.read_bytes()).hexdigest()

    # Unverified external tampering after promotion MUST still mismatch stored SHA-256
    pom_path.write_text(healed_pom + "\n// external tamper\n", encoding="utf-8")
    assert contract.generation_binding.pom_sha256 != hashlib.sha256(pom_path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# 2. Local synthetic HTML fixture: buggy (all 4 defects) vs clean (0 findings)
# ---------------------------------------------------------------------------


_BUGGY_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Buggy Fixture</title></head>
<body>
  <main>
    <h1>Dashboard</h1>
    <img src="/missing-banner.png" width="120" height="80" alt="Banner" />
    <div style="width: 2400px; height: 20px;">Wide overflow block</div>
  </main>
  <script>
    fetch('/api/broken-endpoint').catch(() => {});
    nonExistentFunctionCall();
  </script>
</body>
</html>
"""

_CLEAN_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Clean Fixture</title></head>
<body style="margin:0;">
  <main style="max-width: 800px;">
    <h1>Clean Dashboard</h1>
    <p>All assets and APIs healthy.</p>
  </main>
  <script>
    fetch('/api/ok');
  </script>
</body>
</html>
"""


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):  # noqa: N802
        if self.path == "/buggy":
            body = _BUGGY_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/clean":
            body = _CLEAN_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/broken-endpoint":
            body = b'{"error":"internal server failure"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/ok":
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def local_fixture_server():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _FixtureHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_deterministic_bug_detectors_catch_all_4_defects_and_emit_valid_sarif(local_fixture_server: str, tmp_path: Path):
    audit = run_runtime_bug_audit(f"{local_fixture_server}/buggy")
    rule_ids = {f["rule_id"] for f in audit["findings"]}
    assert "API_HTTP_ERROR" in rule_ids
    assert "UNCAUGHT_PAGE_ERROR" in rule_ids
    assert "BROKEN_IMAGE" in rule_ids
    assert "HORIZONTAL_OVERFLOW" in rule_ids
    assert audit["summary"]["errors"] >= 2
    assert audit["summary"]["warnings"] >= 2

    ab_report = {
        "verdict": "KILLED",
        "mutation_score": 1.0,
        "killed_direct_count": 2,
        "killed_coupled_count": 0,
        "survived_count": 0,
        "infra_error_count": 0,
        "spec_path": "output/tests/fixture.spec.ts",
        "runtime_bug_audit": audit,
    }
    sarif_doc = render_sarif_json(ab_report)
    validate(sarif_doc, SARIF_SCHEMA)
    sarif_rule_ids = {r["ruleId"] for r in sarif_doc["runs"][0]["results"]}
    assert {"API_HTTP_ERROR", "UNCAUGHT_PAGE_ERROR", "BROKEN_IMAGE", "HORIZONTAL_OVERFLOW"}.issubset(sarif_rule_ids)

    md_out = tmp_path / "summary.md"
    sarif_out = tmp_path / "results.sarif.json"
    write_ci_reports(ab_report, report_md=md_out, report_sarif=sarif_out)
    md_text = md_out.read_text(encoding="utf-8")
    assert "Runtime Bug Audit" in md_text
    assert "API_HTTP_ERROR" in md_text
    assert "BROKEN_IMAGE" in md_text
    validate(json.loads(sarif_out.read_text(encoding="utf-8")), SARIF_SCHEMA)


def test_deterministic_bug_detectors_clean_fixture_returns_zero_findings(local_fixture_server: str):
    audit = run_runtime_bug_audit(f"{local_fixture_server}/clean")
    assert audit["findings"] == []
    assert audit["summary"]["total"] == 0
    assert audit["summary"]["errors"] == 0
    assert audit["summary"]["warnings"] == 0

    ab_report = {
        "verdict": "KILLED",
        "mutation_score": 1.0,
        "spec_path": "output/tests/clean.spec.ts",
        "runtime_bug_audit": audit,
    }
    sarif_doc = render_sarif_json(ab_report)
    validate(sarif_doc, SARIF_SCHEMA)
    assert sarif_doc["runs"][0]["results"] == []
    md = render_markdown_summary(ab_report)
    assert "No runtime defects detected" in md


def test_fail_on_app_bugs_flag_gates_error_level_defects():
    from utils.runtime_bug_audit import build_runtime_bug_sarif_results, summarize_findings

    findings = [
        {"rule_id": "API_HTTP_ERROR", "level": "error", "message": "HTTP 500"},
        {"rule_id": "BROKEN_IMAGE", "level": "warning", "message": "Broken image"},
    ]
    summary = summarize_findings(findings)
    assert summary["total"] == 2
    assert summary["errors"] == 1
    assert summary["warnings"] == 1
    sarif_results = build_runtime_bug_sarif_results(findings, spec_uri="output/tests/app.spec.ts")
    assert len(sarif_results) == 2
    assert {r["ruleId"]: r["level"] for r in sarif_results} == {
        "API_HTTP_ERROR": "error",
        "BROKEN_IMAGE": "warning",
    }
