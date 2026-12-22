"""Unit & integration tests for Stage 2.6: Rule 12 emitter disambiguation, storageState auth, seed/teardown hooks, parallel suite runner, and CI template."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from jsonschema import validate

from main_v5 import PipelineOrchestratorV5, validate_storage_state_file
from schemas.test_plan_ir import (
    ActionKind,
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
from utils.runtime_bug_audit import run_runtime_bug_audit
from utils.suite_runner import run_suite
from validators.report_exporters import render_markdown_summary, render_sarif_json

REPO_ROOT = Path(__file__).resolve().parents[1]
SARIF_SCHEMA = json.loads((REPO_ROOT / "tests" / "schemas" / "sarif-2.1.0.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Rule 12 emitter disambiguation (real Node ts_emitter.js + ast_validator.js)
# ---------------------------------------------------------------------------


def test_ts_emitter_disambiguates_duplicate_role_and_passes_real_ast_rule12():
    ir = TestPlanIR(
        module_name="docs_nav",
        pom_class_name="DocsNavPage",
        pom_instance_name="docsNavPage",
        base_url="https://docs.example.test",
        route_path="/start",
        test_title="Open guide link",
        locators=[
            LocatorChainIR(
                property_name="guideLink",
                role="link",
                match_mode=MatchMode.EXACT,
                value="guide",
                nth_index=None,
                container=None,
            )
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                steps=[ActionStepIR(kind=ActionKind.CLICK, target_property="guideLink")],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="/start"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify guide URL",
                    kind=AssertionKind.TO_HAVE_URL,
                    expected_regex_pattern=r"\/guide",
                    expected_regex_flags="i",
                ),
            ),
        ],
    )

    run_tmp = REPO_ROOT / "qa-artifacts" / f"_pytest_v26_r12_{uuid.uuid4().hex[:8]}"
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
        ir_path = run_tmp / "ir.json"
        ir_path.write_text(ir.model_dump_json(indent=2), encoding="utf-8")
        pom_out = pages_dir / "docs_navPage.ts"
        spec_out = tests_dir / "docs_nav.spec.ts"

        env = dict(os.environ)
        env["QA_DUPLICATE_ROLES"] = json.dumps({"link::guide": 3})
        env["QA_WORKSPACE_OUTPUT"] = str(out_dir.resolve())

        emit_proc = subprocess.run(
            ["node", str(REPO_ROOT / "validators" / "ts_emitter.js"), str(ir_path), str(pom_out), str(spec_out)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert emit_proc.returncode == 0, f"ts_emitter failed: {emit_proc.stdout}\n{emit_proc.stderr}"
        pom_code = pom_out.read_text(encoding="utf-8")
        assert ".nth(0)" in pom_code

        ast_proc = subprocess.run(
            ["node", str(REPO_ROOT / "validators" / "ast_validator.js"), str(pom_out), str(spec_out)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert ast_proc.returncode == 0, f"ast_validator Rule 12 failed:\n{ast_proc.stdout}\n{ast_proc.stderr}"
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 2. Live cookie-gated local HTTP fixture with --storage-state (zero token leak)
# ---------------------------------------------------------------------------


_SECRET_COOKIE = "SECRET_SESSION_TOKEN_987654"

_AUTH_APP_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Cookie App</title></head>
<body>
  <main><h1>Secure Area</h1></main>
  <script>fetch('/api/me');</script>
</body></html>
"""


class _CookieAuthHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):  # noqa: N802
        if self.path == "/":
            body = _AUTH_APP_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/me":
            cookie_hdr = self.headers.get("Cookie", "")
            if f"session_id={_SECRET_COOKIE}" in cookie_hdr:
                body = b'{"user":"authenticated"}'
                self.send_response(200)
            else:
                body = b'{"error":"unauthorized"}'
                self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


@pytest.fixture(scope="module")
def cookie_fixture_server():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _CookieAuthHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_storage_state_authenticates_cookie_fixture_and_never_leaks_cookie(cookie_fixture_server: str, tmp_path: Path):
    # Invalid storage state fails fast
    with pytest.raises(ValueError):
        validate_storage_state_file(tmp_path / "does_not_exist.json")

    # Without storageState: /api/me returns 401 -> API_HTTP_ERROR
    unauth = run_runtime_bug_audit(f"{cookie_fixture_server}/")
    assert any(f["rule_id"] == "API_HTTP_ERROR" and f.get("status") == 401 for f in unauth["findings"])

    # With valid storageState: /api/me returns 200 -> 0 findings, zero secret leak in SARIF/MD
    ss_path = tmp_path / "storageState.json"
    ss_path.write_text(
        json.dumps({
            "cookies": [{
                "name": "session_id",
                "value": _SECRET_COOKIE,
                "domain": "127.0.0.1",
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": False,
                "sameSite": "Lax",
            }],
            "origins": [],
        }),
        encoding="utf-8",
    )
    validated = validate_storage_state_file(ss_path)
    authed = run_runtime_bug_audit(f"{cookie_fixture_server}/", storage_state_path=validated)
    assert authed["findings"] == []

    report = {"verdict": "KILLED", "mutation_score": 1.0, "storage_state_used": True, "runtime_bug_audit": authed}
    sarif_txt = json.dumps(render_sarif_json(report))
    md_txt = render_markdown_summary(report)
    assert _SECRET_COOKIE not in sarif_txt
    assert _SECRET_COOKIE not in md_txt
    assert _SECRET_COOKIE not in json.dumps(authed)


# ---------------------------------------------------------------------------
# 3. --seed-cmd fail-closed before Explorer + guaranteed --teardown-cmd in finally
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_cmd_failure_aborts_with_exit_2_without_explorer_and_runs_teardown(tmp_path: Path, monkeypatch):
    teardown_marker = tmp_path / "teardown_ran.txt"
    seed_cmd = f'{sys.executable} -c "import sys; sys.exit(1)"'
    teardown_cmd = f'{sys.executable} -c "from pathlib import Path; Path(r\'{teardown_marker}\').write_text(\'ok\')"'

    orch = PipelineOrchestratorV5(
        prd_path=None,
        workflow="Verify login",
        base_url="https://app.example.test",
        use_auth=False,
        seed_cmd=seed_cmd,
        teardown_cmd=teardown_cmd,
        seed_timeout=30,
    )
    explorer_mock = AsyncMock()
    monkeypatch.setattr(orch, "_phase_explorer", explorer_mock)
    monkeypatch.setattr(orch, "_finalize_run", AsyncMock(return_value=2))

    code = await orch.run()
    assert code == 2
    assert explorer_mock.await_count == 0
    assert teardown_marker.exists() and teardown_marker.read_text() == "ok"


# ---------------------------------------------------------------------------
# 4. Parallel suite_runner.py: isolated dirs, merged valid SARIF 2.1.0, exit 2 on partial fail
# ---------------------------------------------------------------------------


def test_suite_runner_merges_sarif_and_returns_exit_2_on_partial_failure(tmp_path: Path):
    manifest_path = tmp_path / "suite.json"
    manifest_path.write_text(
        json.dumps({
            "workers": 2,
            "targets": [
                {"id": "target_pass", "url": "https://a.example.test", "goal": "Goal A"},
                {"id": "target_fail", "url": "https://b.example.test", "goal": "Goal B"},
            ],
        }),
        encoding="utf-8",
    )

    def _fake_exec(target: dict, target_out_dir: Path) -> dict:
        tid = target["id"]
        sarif_p = target_out_dir / "results.sarif.json"
        sarif_doc = render_sarif_json({
            "verdict": "KILLED" if tid == "target_pass" else "SURVIVED",
            "spec_path": f"{tid}.spec.ts",
            "survived_mutations": [] if tid == "target_pass" else [
                {"mutation_id": "M1", "action_kind": "click", "target_property": "saveBtn", "line_number": 12}
            ],
        })
        sarif_p.write_text(json.dumps(sarif_doc, indent=2), encoding="utf-8")
        return {
            "id": tid,
            "url": target["url"],
            "exit_code": 0 if tid == "target_pass" else 2,
            "duration_s": 1.2,
            "mutation_score": 1.0 if tid == "target_pass" else 0.5,
            "killed_direct": 1,
            "killed_coupled": 0,
            "survived": 0 if tid == "target_pass" else 1,
            "runtime_bugs": 0,
            "sarif_path": str(sarif_p),
            "output_dir": str(target_out_dir),
        }

    md_out = tmp_path / "out_summary.md"
    sarif_out = tmp_path / "out_merged.sarif"
    exit_code, summary = run_suite(
        manifest_path,
        workers=2,
        output_base=tmp_path / "output",
        report_md=md_out,
        report_sarif=sarif_out,
        executor_fn=_fake_exec,
    )
    assert exit_code == 2
    assert summary["passed_count"] == 1
    assert summary["total_targets"] == 2
    assert md_out.exists() and "target_pass" in md_out.read_text(encoding="utf-8")
    assert sarif_out.exists()
    merged = json.loads(sarif_out.read_text(encoding="utf-8"))
    validate(merged, SARIF_SCHEMA)
    assert len(merged["runs"][0]["results"]) == 1
    assert "[target_fail]" in merged["runs"][0]["results"][0]["message"]["text"]


# ---------------------------------------------------------------------------
# 5. Drop-in GitHub Actions SARIF template validation
# ---------------------------------------------------------------------------


def test_github_actions_sarif_template_valid_yaml_and_required_steps():
    tpl_path = REPO_ROOT / "templates" / "github-actions-sarif.yml"
    assert tpl_path.exists()
    raw = tpl_path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    steps = doc["jobs"]["ablation-gate"]["steps"]
    upload_steps = [s for s in steps if str(s.get("uses", "")).startswith("github/codeql-action/upload-sarif@v3")]
    assert len(upload_steps) == 1
    assert upload_steps[0].get("if") == "always()"
    assert "$GITHUB_STEP_SUMMARY" in raw
    assert "--verify-ablation" in raw
    assert "--report-sarif" in raw
