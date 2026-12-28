"""Phase 3 Enterprise Layer verification suite (`v5.3-enterprise-layer`).

Covers:
  1. Multi-role `storageState` save (`--save-auth-profile`) + authenticated reload (`--auth-profile`)
     + emitted `test.use({ storageState: ... })` passing AST Gate & Per-Action Ablation Gate + secret hygiene.
  2. Real subprocess MCP stdio handshake (`python mcp_server.py`) via official `mcp` SDK client:
     `tools/list` returns all 3 tools + live `verify_playwright_spec` calls (`KILLED` and `SURVIVED` attribution).
  3. CI PR Markdown reporter (`dist/prReporter.js`) classifying a mixed batch (`KILLED`, `SURVIVED`, `APP_BUG`,
     `AST_ERROR`) and enforcing strict CI exit codes (`1` vs `0`).
"""

from __future__ import annotations

import asyncio
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit
from pathlib import Path
from typing import Any

from agents.explorer_v2.tao_runner import TAOAction, TAODeciderContext
from schemas.execution_plan import Postcondition, SubGoal, TestContract
from utils.v4_contract_compiler import REPO_ROOT, resolve_auth_profile_path, run_v4_pipeline
from validators.standalone_ablation_gate import resolve_standalone_gate_cli


class _MultiRoleAppServer:
    """Self-contained local cookie-authenticated multi-role app for deterministic storageState E2E testing."""

    def __init__(self) -> None:
        self.secret_tokens = {
            "admin": "tok_secret_admin_99887766",
            "member": "tok_secret_member_11223344",
        }
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def start(self) -> str:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _read_role(self) -> str | None:
                raw_cookie = self.headers.get("Cookie") or ""
                jar = SimpleCookie()
                jar.load(raw_cookie)
                morsel = jar.get("qa_session_token")
                if not morsel:
                    return None
                val = morsel.value
                for role_name, secret_val in outer.secret_tokens.items():
                    if val == secret_val:
                        return role_name
                return None

            def _send_html(self, status: int, body: str, extra_headers: dict[str, str] | None = None) -> None:
                payload = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path == "/login":
                    self._send_html(
                        200,
                        """<!doctype html>
                        <html><body>
                          <h1>Portal Sign In</h1>
                          <form method="POST" action="/login">
                            <label for="acct">Account</label>
                            <input id="acct" name="account" type="text" />
                            <button type="submit">Enter Portal</button>
                          </form>
                        </body></html>""",
                    )
                    return

                if parsed.path == "/workspace":
                    role = self._read_role()
                    if not role:
                        self.send_response(302)
                        self.send_header("Location", "/login")
                        self.end_headers()
                        return
                    controls = (
                        '<button id="actBtn" onclick="document.getElementById(\'out\').textContent=\'Policy published by admin\'">Publish Policy</button>'
                        if role == "admin"
                        else '<p>Read-only member view</p>'
                    )
                    self._send_html(
                        200,
                        f"""<!doctype html>
                        <html><body>
                          <h1>Workspace ({role})</h1>
                          {controls}
                          <div id="out" role="status">Idle</div>
                        </body></html>""",
                    )
                    return

                self._send_html(404, "<h1>Not Found</h1>")

            def do_POST(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path == "/login":
                    length = int(self.headers.get("Content-Length") or "0")
                    raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
                    fields = parse_qs(raw_body)
                    acct = (fields.get("account") or [""])[0].strip().lower()
                    if acct in outer.secret_tokens:
                        tok = outer.secret_tokens[acct]
                        self.send_response(302)
                        self.send_header("Set-Cookie", f"qa_session_token={tok}; Path=/; HttpOnly")
                        self.send_header("Location", "/workspace")
                        self.end_headers()
                        return
                    self._send_html(401, "<h1>Unauthorized</h1>")
                    return
                self._send_html(404, "<h1>Not Found</h1>")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class _ScriptedRoleDecider:
    """Deterministic callable decider used to test storageState save & authenticated execution without live LLM variance."""

    def __init__(self, account_to_fill: str | None = None) -> None:
        self.account_to_fill = account_to_fill
        self._filled = False
        self._clicked = False

    def __call__(self, ctx: TAODeciderContext) -> TAOAction:
        snap = ctx.snapshot
        if self.account_to_fill:
            if not self._filled:
                tb = next((e for e in snap.elements if e.role == "textbox"), None)
                assert tb is not None, f"Expected login textbox, got {snap.elements}"
                self._filled = True
                return TAOAction(action="fill", node_id=tb.node_id, value=self.account_to_fill, reason="fill account")
            if not self._clicked:
                btn = next((e for e in snap.elements if e.role == "button"), None)
                assert btn is not None
                self._clicked = True
                return TAOAction(action="click", node_id=btn.node_id, reason="submit login")
            hd = next((e for e in snap.elements if "Workspace" in e.name), None)
            ev_ids = [hd.node_id] if hd else []
            return TAOAction(action="subgoal_done", evidence_node_ids=ev_ids, reason="logged in")

        if not self._clicked:
            btn = next((e for e in snap.elements if e.role == "button" and "Publish" in e.name), None)
            assert btn is not None, f"Expected authenticated Publish Policy button without login wall, got {snap.elements}"
            self._clicked = True
            return TAOAction(action="click", node_id=btn.node_id, reason="publish policy as authenticated admin")
        st = next((e for e in snap.elements if "Policy published by admin" in e.name), None)
        ev_ids = [st.node_id] if st else []
        return TAOAction(action="subgoal_done", evidence_node_ids=ev_ids, reason="published")


def test_pillar1_multirole_storage_state_save_reload_and_ablation(tmp_path: Path) -> None:
    app = _MultiRoleAppServer()
    base_url = app.start()
    admin_profile = "_pytest_v53_admin"
    member_profile = "_pytest_v53_member"
    admin_path = resolve_auth_profile_path(admin_profile)
    member_path = resolve_auth_profile_path(member_profile)

    try:
        # 1. Save both admin and member storageState profiles
        for role_name, prof_name in (("admin", admin_profile), ("member", member_profile)):
            login_contract = TestContract(
                contract_id=f"CT-10{1 if role_name == 'admin' else 2}",
                title=f"Sign in as {role_name}",
                raw_goal=f"Sign in as {role_name} and reach workspace",
                start_url=f"{base_url}/login",
                subgoals=[
                    SubGoal(
                        id="SG-1",
                        order=1,
                        kind="auth",
                        intent=f"Authenticate as {role_name}",
                        max_actions=5,
                        postconditions=[
                            Postcondition(
                                id="PC-1",
                                kind="text_visible",
                                description=f"Workspace ({role_name}) heading is visible",
                                expected_signals=[f"Workspace ({role_name})"],
                            )
                        ],
                    )
                ],
            )
            cfile = tmp_path / f"login_{role_name}.yaml"
            cfile.write_text(login_contract.to_yaml_str(), encoding="utf-8")
            rc, summary = asyncio.run(
                run_v4_pipeline(
                    contract_path=cfile,
                    output_root=REPO_ROOT / "qa-artifacts" / f"_pytest_v53_save_{role_name}",
                    run_id=f"pytest-v53-save-{role_name}",
                    decider=_ScriptedRoleDecider(account_to_fill=role_name),
                    save_auth_profile=prof_name,
                    max_repair_rounds=0,
                )
            )
            assert rc == 0, f"Login save failed for {role_name}: {summary}"
            saved_p = resolve_auth_profile_path(prof_name)
            assert saved_p.is_file()
            assert summary.get("saved_cookies_count", 0) >= 1
            # Secret hygiene: raw cookie token must NEVER leak into v4_trace.json or v4_verdict.json
            secret_tok = app.secret_tokens[role_name]
            assert secret_tok not in Path(summary["trace_path"]).read_text(encoding="utf-8")
            assert secret_tok not in (REPO_ROOT / "qa-artifacts" / f"_pytest_v53_save_{role_name}" / "v4_verdict.json").read_text(encoding="utf-8")

        # 2. Reload authenticated admin profile directly on protected `/workspace` (skipping `/login` completely!)
        protected_contract = TestContract(
            contract_id="CT-103",
            title="Publish policy from authenticated admin workspace",
            raw_goal="Open protected workspace as admin and publish policy",
            start_url=f"{base_url}/workspace",
            auth_profile=admin_profile,
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="act",
                    intent="Click Publish Policy and confirm status updates",
                    max_actions=4,
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="Status displays Policy published by admin",
                            expected_signals=["Policy published by admin"],
                        )
                    ],
                )
            ],
        )
        pfile = tmp_path / "protected_admin.yaml"
        pfile.write_text(protected_contract.to_yaml_str(), encoding="utf-8")
        auth_out_root = REPO_ROOT / "qa-artifacts" / "_pytest_v53_auth_run"
        rc_auth, sum_auth = asyncio.run(
            run_v4_pipeline(
                contract_path=pfile,
                output_root=auth_out_root,
                decider=_ScriptedRoleDecider(account_to_fill=None),
                auth_profile=admin_profile,
                verify_ablation=True,
                max_mutations=4,
                max_repair_rounds=0,
            )
        )
        assert rc_auth == 0, f"Authenticated run failed: {sum_auth}"
        assert sum_auth["verdict"] == "PASSED"
        spec_file = Path(sum_auth["spec_path"])
        spec_text = spec_file.read_text(encoding="utf-8")
        assert f'test.use({{ storageState: process.env.PW_STORAGE_STATE || ".auth/{admin_profile}.json" }});' in spec_text
        assert "clearCookies()" not in spec_text
        assert sum_auth["ast"]["passed"] is True
        assert sum_auth["ablation"]["verdict"] == "KILLED"
        assert sum_auth["ablation"]["post_hardening_score"] == 1.0
    finally:
        app.stop()
        admin_path.unlink(missing_ok=True)
        member_path.unlink(missing_ok=True)


def test_pillar2_real_mcp_stdio_sdk_handshake_and_verify_spec() -> None:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    work_dir = REPO_ROOT / "qa-artifacts" / "_pytest_v53_mcp_stdio" / "output" / "tests"
    work_dir.mkdir(parents=True, exist_ok=True)

    honest_spec = work_dir / "honest_counter.spec.ts"
    honest_spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('honest action check', async ({ page }) => {\n"
        "  await page.setContent('<button onclick=\"this.textContent=\\'Verified\\'\">Apply</button>');\n"
        "  await page.getByRole('button', { name: 'Apply', exact: true }).click();\n"
        "  await expect(page.getByRole('button', { name: 'Verified', exact: true })).toHaveText('Verified');\n"
        "});\n",
        encoding="utf-8",
    )

    weak_spec = work_dir / "weak_unasserted.spec.ts"
    weak_spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('weak unasserted fill', async ({ page }) => {\n"
        "  await page.setContent('<h1>Form</h1><label for=\"n\">Title</label><input id=\"n\" />');\n"
        "  await page.getByLabel('Title', { exact: true }).fill('Draft');\n"
        "  await expect(page.getByRole('heading', { name: 'Form', exact: true })).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )

    async def _exercise_mcp_stdio() -> tuple[list[str], dict[str, Any], dict[str, Any]]:
        server_params = StdioServerParameters(
            command=sys.executable,
            args=[str(REPO_ROOT / "mcp_server.py")],
            cwd=str(REPO_ROOT),
        )
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                names = [t.name for t in tools_res.tools]

                res_killed = await session.call_tool(
                    "verify_playwright_spec",
                    {
                        "spec_path": str(honest_spec),
                        "max_mutations": 4,
                        "baseline_retries": 1,
                    },
                )
                killed_json = json.loads(res_killed.content[0].text)

                res_surv = await session.call_tool(
                    "verify_playwright_spec",
                    {
                        "spec_path": str(weak_spec),
                        "max_mutations": 4,
                        "baseline_retries": 0,
                    },
                )
                surv_json = json.loads(res_surv.content[0].text)
                return names, killed_json, surv_json

    tool_names, killed_payload, survived_payload = asyncio.run(_exercise_mcp_stdio())
    assert set(tool_names) == {
        "verify_playwright_spec",
        "generate_verified_test",
        "capture_auth_profile",
    }

    assert killed_payload["verdict"] == "KILLED", f"Unexpected killed payload: {killed_payload}"
    assert killed_payload["score"] == 1.0
    assert killed_payload["killed"] >= 1
    assert killed_payload["ast_errors"] == []
    assert killed_payload["surviving_actions"] == []

    assert survived_payload["verdict"] == "SURVIVED", f"Unexpected survived payload: {survived_payload}"
    assert survived_payload["score"] == 0.0
    assert len(survived_payload["surviving_actions"]) == 1
    surv_item = survived_payload["surviving_actions"][0]
    assert surv_item["line"] == 4
    assert ".fill('Draft')" in surv_item["code"]
    assert "expect(" in surv_item["fix_hint"]


def test_pillar3_pr_markdown_reporter_mixed_batch_and_exit_codes(tmp_path: Path) -> None:
    gate_cli = resolve_standalone_gate_cli()
    assert gate_cli is not None
    pr_reporter_js = gate_cli.parent / "prReporter.js"
    assert pr_reporter_js.is_file(), f"Expected compiled prReporter.js at {pr_reporter_js}"

    sample_spec = tmp_path / "checkout.spec.ts"
    sample_spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('checkout', async ({ page }) => {\n"
        "  await page.goto('/cart');\n"
        "  await page.getByLabel('Coupon').fill('SAVE10');\n"
        "  await expect(page.getByRole('heading', { name: 'Cart' })).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )

    mixed_json = tmp_path / "mixed_verdicts.json"
    mixed_entries = [
        {
            "spec_path": "tests/verified_flow.spec.ts",
            "verdict": "PASSED",
            "ast": {"passed": True, "violations": []},
            "ablation": {"verdict": "KILLED", "killed_count": 3, "mutants_run": 3, "post_hardening_score": 1.0},
        },
        {
            "spec_path": str(sample_spec),
            "verdict": "SURVIVED",
            "ast": {"passed": True, "violations": []},
            "ablation": {
                "verdict": "SURVIVED",
                "killed_count": 0,
                "mutants_run": 1,
                "post_hardening_score": 0.0,
                "survived_mutations": [
                    {"actionIndex": 0, "action": 'Locator.fill(internal:label="Coupon"s)'}
                ],
            },
        },
        {
            "spec_path": "tests/orders_api.spec.ts",
            "verdict": "APP_BUG",
            "classification_reason": "Server returned HTTP 500 during workflow (POST /api/orders -> 500).",
            "ast": {"passed": True, "violations": []},
        },
        {
            "spec_path": "tests/flaky_sleep.spec.ts",
            "verdict": "FAILED_AST",
            "ast": {
                "passed": False,
                "violations": [
                    {"ruleId": 5, "ruleName": "No waitForTimeout", "line": 12, "message": "Banned static wait"}
                ],
            },
        },
    ]
    mixed_json.write_text(json.dumps(mixed_entries, indent=2), encoding="utf-8")

    md_out = tmp_path / "pr_report.md"
    proc_mixed = subprocess.run(
        ["node", str(pr_reporter_js), str(mixed_json), "--markdown-out", str(md_out)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc_mixed.returncode == 1, f"Expected exit 1 on mixed batch, got {proc_mixed.returncode}: {proc_mixed.stderr}"
    rendered = md_out.read_text(encoding="utf-8")
    assert "PASS (KILLED)" in rendered
    assert "FAKE-GREEN BLOCKED (SURVIVED)" in rendered
    assert "L4:" in rendered and ".fill('SAVE10')" in rendered
    assert "APP BUG DETECTED (APP_BUG)" in rendered
    assert "STATIC GATE BLOCKED (AST_ERROR)" in rendered

    clean_json = tmp_path / "all_killed.json"
    clean_json.write_text(json.dumps([mixed_entries[0]], indent=2), encoding="utf-8")
    proc_clean = subprocess.run(
        ["node", str(pr_reporter_js), str(clean_json)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc_clean.returncode == 0, f"Expected exit 0 when every spec is KILLED 1.0, got {proc_clean.returncode}"


def test_v531_http_500_raises_app_bug_with_zero_repairs_not_test_bug(tmp_path: Path) -> None:
    """Verify HTTP 500 during happy-path TAO or Playwright replay raises APP_BUG immediately with 0 repairs."""
    from utils.v4_repair_loop import classify_playwright_failure, run_v4_verify_and_repair_loop

    class _Faulty500Server:
        def __init__(self) -> None:
            self._server: ThreadingHTTPServer | None = None
            self._thread: threading.Thread | None = None
            self.base_url: str = ""

        def start(self) -> str:
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8") -> None:
                    raw = body.encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    self._send(
                        200,
                        """<!doctype html><html><body>
                          <h1>Record Board</h1>
                          <form id="f">
                            <label for="rec">Record name</label>
                            <input id="rec" type="text" />
                            <button type="submit">Save record</button>
                          </form>
                          <div role="status" id="st"></div>
                          <script>
                            document.getElementById('f').addEventListener('submit', async (e) => {
                              e.preventDefault();
                              const r = await fetch('/api/records', { method: 'POST', body: '{}' });
                              document.getElementById('st').textContent = r.ok ? 'Saved' : 'Save failed';
                            });
                          </script>
                        </body></html>""",
                    )

                def do_POST(self) -> None:
                    self._send(500, '{"error":"internal_db_failure"}', "application/json")

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            host, port = self._server.server_address
            self.base_url = f"http://{host}:{port}"
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
            return self.base_url

        def stop(self) -> None:
            if self._server is not None:
                self._server.shutdown()
                self._server.server_close()

    class _SubmitRecordDecider:
        def __init__(self) -> None:
            self._step = 0

        def __call__(self, ctx: TAODeciderContext) -> TAOAction:
            self._step += 1
            if self._step == 1:
                tb = next(e for e in ctx.snapshot.elements if e.role == "textbox")
                return TAOAction(action="fill", node_id=tb.node_id, value="Alpha Record", reason="fill record")
            if self._step == 2:
                btn = next(e for e in ctx.snapshot.elements if e.role == "button")
                return TAOAction(action="click", node_id=btn.node_id, reason="submit record")
            return TAOAction(action="subgoal_done", reason="done")

    srv = _Faulty500Server()
    base_url = srv.start()
    try:
        contract = TestContract(
            contract_id="CT-500",
            title="Create record in board",
            raw_goal="Type Alpha Record into Record name, click Save record, and confirm it is saved.",
            start_url=f"{base_url}/",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="act",
                    intent="Submit Alpha Record",
                    max_actions=5,
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="Saved confirmation is visible",
                            expected_signals=["Saved"],
                        )
                    ],
                )
            ],
        )
        cfile = tmp_path / "fault_500.yaml"
        cfile.write_text(contract.to_yaml_str(), encoding="utf-8")
        out_root = tmp_path / "run_500"
        rc, summary = asyncio.run(
            run_v4_pipeline(
                contract_path=cfile,
                output_root=out_root,
                decider=_SubmitRecordDecider(),
                max_repair_rounds=2,
            )
        )
        assert rc == 1, f"Expected non-zero exit code 1 on HTTP 500, got {rc}: {summary}"
        assert summary["verdict"] == "APP_BUG"
        assert summary["repair_rounds_used"] == 0
        assert "500" in str(summary.get("app_bug_reason") or "")
        assert "/api/records" in str(summary.get("app_bug_reason") or "")
        assert len(summary.get("app_bug_signals") or []) >= 1
        assert summary["app_bug_signals"][0]["status"] == 500

        # Verify v4_verdict.json maps cleanly to APP BUG DETECTED (APP_BUG) in prReporter.js
        gate_cli = resolve_standalone_gate_cli()
        assert gate_cli is not None
        pr_proc = subprocess.run(
            ["node", str(gate_cli.parent / "prReporter.js"), str(out_root / "v4_verdict.json")],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert pr_proc.returncode == 1
        assert "APP BUG DETECTED (APP_BUG)" in pr_proc.stdout
        assert "500" in pr_proc.stdout
    finally:
        srv.stop()

    # Layer 2 check: even if Playwright visually passed, captured 5xx signal raises APP_BUG with 0 repairs
    spec_f = tmp_path / "visual_pass_500.spec.ts"
    spec_f.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('save', async ({ page }) => {\n"
        "  await page.goto('/');\n"
        "  await page.getByRole('button', { name: 'Save' }).click();\n"
        "  await expect(page.getByRole('heading')).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )
    repair_called = False

    def _forbid_repair(_prompt: str) -> str:
        nonlocal repair_called
        repair_called = True
        return "{}"

    loop_res = run_v4_verify_and_repair_loop(
        spec_f,
        out_dir=tmp_path,
        origin_url="http://127.0.0.1:9999",
        use_auth=False,
        verify_ablation=True,
        max_mutations=4,
        reset_state_cmd=None,
        env_values=None,
        trace_payload={"planned_contract": {"raw_goal": "Save record and confirm it persists."}},
        max_repair_rounds=2,
        repair_llm_callable=_forbid_repair,
        playwright_runner=lambda _p: {
            "passed": True,
            "returncode": 0,
            "stdout": "1 passed",
            "stderr": "",
            "app_bug_signals": [
                {"kind": "http_5xx", "status": 500, "method": "POST", "url": "http://127.0.0.1:9999/api/items"}
            ],
        },
        ablation_runner=lambda _p: {"verdict": "KILLED", "post_hardening_score": 1.0},
    )
    assert loop_res["verdict"] == "APP_BUG"
    assert loop_res["exit_code"] == 1
    assert loop_res["repair_rounds_used"] == 0
    assert repair_called is False

    # Intentional error-path goal is still allowed to test 500 / failure states
    cls_err, _ = classify_playwright_failure(
        "HTTP 500 Internal Server Error",
        "",
        goal="Submit invalid payload and verify the 500 error message is shown.",
    )
    assert cls_err == "TEST_BUG"


def test_v531_repair_guardrail_rejects_enshrining_error_banner_as_expected_assertion(tmp_path: Path) -> None:
    """Verify repair guardrail blocks introducing error-banner assertions on happy-path goals and rolls back byte-exact."""
    from utils.v4_repair_loop import run_v4_verify_and_repair_loop, validate_repaired_spec_guardrails

    orig_spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('add item', async ({ page }) => {\n"
        "  await page.goto('/ledger');\n"
        "  await page.getByLabel('Item name', { exact: true }).fill('Budget Item');\n"
        "  await page.getByRole('button', { name: 'Add item', exact: true }).click();\n"
        "  await expect(page.getByText('Budget Item', { exact: true })).toBeVisible();\n"
        "});\n"
    )
    enshrined_spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('add item', async ({ page }) => {\n"
        "  await page.goto('/ledger');\n"
        "  await page.getByLabel('Item name', { exact: true }).fill('Budget Item');\n"
        "  await page.getByRole('button', { name: 'Add item', exact: true }).click();\n"
        "  await expect(page.getByRole('status')).toHaveText('Save failed');\n"
        "});\n"
    )
    spec_file = tmp_path / "ledger.spec.ts"
    spec_file.write_text(orig_spec, encoding="utf-8")

    # 1. Happy-path goal: MUST reject enshrining 'Save failed'
    ok_happy, errs_happy, _ = validate_repaired_spec_guardrails(
        orig_spec,
        enshrined_spec,
        spec_file,
        trigger="ablation_survived",
        goal="Add Budget Item to the ledger and confirm it appears in the list.",
    )
    assert ok_happy is False
    assert any("attempted to enshrine an application error state" in e for e in errs_happy)

    # 2. Explicit error-path goal: MUST allow asserting 'Save failed'
    ok_err_goal, errs_err_goal, _ = validate_repaired_spec_guardrails(
        orig_spec,
        enshrined_spec,
        spec_file,
        trigger="ablation_survived",
        goal="Trigger a server failure and verify the Save failed error message is displayed.",
    )
    assert ok_err_goal is True, f"Intentional error-path assertion was wrongly blocked: {errs_err_goal}"

    # 3. End-to-end repair loop escalates to APP_BUG and preserves original bytes on disk
    orig_bytes = spec_file.read_bytes()
    loop_res = run_v4_verify_and_repair_loop(
        spec_file,
        out_dir=tmp_path,
        origin_url="http://127.0.0.1:9999",
        use_auth=False,
        verify_ablation=True,
        max_mutations=4,
        reset_state_cmd=None,
        env_values=None,
        trace_payload={"planned_contract": {"raw_goal": "Add Budget Item to the ledger and confirm it appears in the list."}},
        max_repair_rounds=2,
        repair_llm_callable=lambda _p: json.dumps(
            {"diagnosis": "Asserted Save failed status banner", "updated_spec": enshrined_spec}
        ),
        playwright_runner=lambda _p: {"passed": True, "returncode": 0, "stdout": "1 passed", "stderr": ""},
        ablation_runner=lambda _p: {
            "verdict": "SURVIVED",
            "killed_count": 0,
            "mutants_run": 1,
            "post_hardening_score": 0.0,
            "survived_mutations": [{"actionIndex": 0, "action": 'Locator.click(role=button[name="Add item"])'}],
        },
    )
    assert loop_res["verdict"] == "APP_BUG"
    assert loop_res["exit_code"] == 1
    assert spec_file.read_bytes() == orig_bytes
    assert "Save failed" not in spec_file.read_text(encoding="utf-8")


def test_v532_text_node_substring_and_inline_split_binding() -> None:
    """Verify [text] joined sibling spans and inline-split HTML containers both bind cleanly."""
    from playwright.async_api import async_playwright
    from agents.explorer_v2.tao_runner import _aria_container_has_joined_text, _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import capture_xray_snapshot

    async def _run() -> None:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content(
                    """<!doctype html><html><body>
                      <header>
                        <div>Brand</div>
                        <span>Catalog</span>
                        <span>Sort A-Z</span>
                        <select aria-label="Sort"><option>Sort A-Z</option></select>
                      </header>
                      <footer><span class="count"><strong>1</strong> task remaining</span></footer>
                    </body></html>"""
                )
                snap = await capture_xray_snapshot(page)
                # 1. Joined ARIA `[text]` node ("Catalog Sort A-Z") satisfies `text_visible: ["Catalog"]`
                pc_joined = Postcondition(
                    id="PC-1",
                    kind="text_visible",
                    description="Catalog heading is visible",
                    expected_signals=["Catalog"],
                )
                ev1 = await _bind_postcondition_evidence(page, pc_joined, snap, [], [], {})
                assert ev1 is not None, f"Failed to bind joined text node; elements={snap.elements}"
                assert "Catalog" in ev1["observed_text"]
                assert ev1["locator_spec"].startswith(("text=", "text_substr="))

                # 2. Inline-split HTML (`<strong>1</strong> task remaining`) satisfies `text_visible: ["1 task remaining"]`
                assert _aria_container_has_joined_text(snap.aria_snapshot, "1 task remaining")
                pc_split = Postcondition(
                    id="PC-2",
                    kind="text_visible",
                    description="Remaining count shows 1 task remaining",
                    expected_signals=["1 task remaining"],
                )
                ev2 = await _bind_postcondition_evidence(page, pc_split, snap, [], [], {})
                assert ev2 is not None, f"Failed to bind split inline text; aria=\n{snap.aria_snapshot}"
                assert ev2["observed_text"] == "1 task remaining"
                assert ev2["locator_spec"] in ('text="1 task remaining"', 'text_substr="1 task remaining"')
            finally:
                await browser.close()

    asyncio.run(_run())


def test_v532_element_state_binding_with_delta_vs_fail_closed_no_delta() -> None:
    """Verify element_state binds after real DOM/URL delta, fails closed with no delta, and planner strips abstract prose."""
    from playwright.async_api import async_playwright
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import NetworkResponseEvent, capture_xray_snapshot
    from agents.planner_v4 import _sanitize_planned_payload

    # Planner sanitizer drops abstract multi-word prose signals not in raw_goal while keeping concrete tokens
    sanitized = _sanitize_planned_payload(
        {
            "subgoals": [
                {
                    "id": "SG-1",
                    "order": 1,
                    "kind": "act",
                    "intent": "Filter feed",
                    "postconditions": [
                        {
                            "id": "PC-1",
                            "kind": "element_state",
                            "description": "Filtered articles are displayed",
                            "expected_signals": ["filtered tag articles visible", "Summary"],
                            "required": True,
                            "immutable": True,
                        }
                    ],
                }
            ]
        },
        raw_goal="Click the tag filter and confirm Summary appears.",
        start_url="http://127.0.0.1:9999/",
        auth_profile=None,
        reset_state_cmd=None,
    )
    assert sanitized["subgoals"][0]["postconditions"][0]["expected_signals"] == ["Summary"]

    async def _run() -> None:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content(
                    """<!doctype html><html><body>
                      <h1>Guide Overview</h1>
                      <p>New content rendered</p>
                    </body></html>"""
                )
                snap = await capture_xray_snapshot(page)
                pc = Postcondition(
                    id="PC-1",
                    kind="element_state",
                    description="Filtered feed articles are displayed",
                    expected_signals=["filtered feed articles visible"],
                )
                # Fail closed when NO action ran and NO DOM/URL delta occurred
                ev_no_delta = await _bind_postcondition_evidence(
                    page, pc, snap, [], [], {}, steps_recorded=0, subgoal_start_url=snap.url
                )
                assert ev_no_delta is None

                # Succeeds when an action ran + 2xx API + DOM additions occurred
                added_keys = {el.stable_key for el in snap.elements}
                ev_with_delta = await _bind_postcondition_evidence(
                    page,
                    pc,
                    snap,
                    [],
                    [NetworkResponseEvent(method="GET", path="/api/feed", status=200, ok=True, duration_ms=10)],
                    {},
                    steps_recorded=1,
                    subgoal_start_url="http://127.0.0.1:9999/home",
                    subgoal_added_keys=added_keys,
                )
                assert ev_with_delta is not None
                assert ev_with_delta["role"] == "heading"
            finally:
                await browser.close()

    asyncio.run(_run())


def test_v532_origin_aware_pageerror_filtering() -> None:
    """Verify INIT third-party/unknown-origin pageerrors are ignored while first-party and post-action pageerrors raise APP_BUG."""
    from agents.explorer_v2.tao_runner import _extract_step_app_bug_signals
    from agents.explorer_v2.xray_observer import PageErrorEvent, StepTelemetry

    # 1. Third-party INIT pageerror -> logged & ignored (NOT APP_BUG)
    tel_3p = StepTelemetry(
        page_error_events=[
            PageErrorEvent(
                message="No ad placements found.",
                stack="Error: No ad placements found.\n    at https://cdn.ads-network.invalid/slot.js:12:4",
                script_url="https://cdn.ads-network.invalid/slot.js",
                is_first_party=False,
            )
        ]
    )
    bugs_3p, ignored_3p = _extract_step_app_bug_signals(
        tel_3p, subgoal_id="INIT", page_url="https://app.example.org/", phase="INIT"
    )
    assert bugs_3p == []
    assert len(ignored_3p) == 1
    assert ignored_3p[0]["script_url"] == "https://cdn.ads-network.invalid/slot.js"

    # 2. First-party INIT pageerror -> immediate APP_BUG
    tel_1p = StepTelemetry(
        page_error_events=[
            PageErrorEvent(
                message="TypeError: Cannot read properties of undefined",
                stack="TypeError\n    at https://app.example.org/assets/main.js:44:9",
                script_url="https://app.example.org/assets/main.js",
                is_first_party=True,
            )
        ]
    )
    bugs_1p, ignored_1p = _extract_step_app_bug_signals(
        tel_1p, subgoal_id="INIT", page_url="https://app.example.org/", phase="INIT"
    )
    assert len(bugs_1p) == 1
    assert ignored_1p == []

    # 3. Post-action pageerror (even unknown origin) -> immediate APP_BUG
    bugs_post, _ = _extract_step_app_bug_signals(
        tel_3p, subgoal_id="SG-1", page_url="https://app.example.org/", phase="SG-1"
    )
    assert len(bugs_post) == 1


def test_v532_agent_audit_jsonl_and_failure_autopsy_json(tmp_path: Path) -> None:
    """Verify agent_audit.jsonl and failure_autopsy.json accurately pin POSTCONDITION_BINDER failure."""

    class _SimpleApp:
        def __init__(self) -> None:
            self._server: ThreadingHTTPServer | None = None

        def start(self) -> str:
            class H(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    body = b"<!doctype html><html><body><h1>Dashboard</h1></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
            h, p = self._server.server_address
            threading.Thread(target=self._server.serve_forever, daemon=True).start()
            return f"http://{h}:{p}"

        def stop(self) -> None:
            if self._server:
                self._server.shutdown()
                self._server.server_close()

    srv = _SimpleApp()
    base_url = srv.start()
    try:
        contract = TestContract(
            contract_id="CT-AUTOPSY",
            title="Missing expected text",
            raw_goal="Confirm NonexistentToken999 is visible on dashboard.",
            start_url=f"{base_url}/",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="assert",
                    intent="Verify NonexistentToken999",
                    max_actions=2,
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="NonexistentToken999 is visible",
                            expected_signals=["NonexistentToken999"],
                        )
                    ],
                )
            ],
        )
        cfile = tmp_path / "autopsy.yaml"
        cfile.write_text(contract.to_yaml_str(), encoding="utf-8")
        out_root = tmp_path / "run_autopsy"
        rc, _ = asyncio.run(
            run_v4_pipeline(
                contract_path=cfile,
                output_root=out_root,
                decider=lambda _ctx: TAOAction(action="subgoal_done", reason="check"),
                max_repair_rounds=0,
            )
        )
        assert rc == 2
        audit_file = out_root / "agent_audit.jsonl"
        autopsy_file = out_root / "failure_autopsy.json"
        assert audit_file.is_file()
        assert autopsy_file.is_file()
        events = [json.loads(ln) for ln in audit_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        stages = {e["stage"] for e in events}
        assert {"CONTRACT_PLANNER", "INIT_LISTENER", "POSTCONDITION_BINDER"} <= stages
        autopsy = json.loads(autopsy_file.read_text(encoding="utf-8"))
        assert autopsy["status"] == "FAILED"
        assert autopsy["first_failed_agent"] == "POSTCONDITION_BINDER"
        assert autopsy["failure_code"] == "PC_TEXT_BIND_MISMATCH"
        assert autopsy["expected_pc"]["id"] == "PC-1"
    finally:
        srv.stop()


def test_v532_gate_baseline_timeout_routes_to_bounded_repair_loop(tmp_path: Path) -> None:
    """Verify Fix 4A: Ablation Gate BASELINE_FAILED TimeoutError routes into bounded repair instead of 0-repair INFRA_ERROR."""
    from utils.v4_repair_loop import run_v4_verify_and_repair_loop

    orig_spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('open modal', async ({ page }) => {\n"
        "  await page.goto('/');\n"
        "  await page.getByRole('button', { name: 'Search', exact: true }).click();\n"
        "  await page.getByRole('searchbox', { name: 'Search', exact: true }).fill('query');\n"
        "  await expect(page.getByRole('searchbox', { name: 'Search', exact: true })).toBeVisible();\n"
        "});\n"
    )
    repaired_spec = (
        "import { test, expect } from '@playwright/test';\n"
        "test('open modal', async ({ page }) => {\n"
        "  await page.goto('/');\n"
        "  await expect(page.getByRole('button', { name: 'Search', exact: true })).toBeEnabled();\n"
        "  await page.getByRole('button', { name: 'Search', exact: true }).click();\n"
        "  await expect(page.getByRole('searchbox', { name: 'Search', exact: true })).toBeVisible();\n"
        "  await page.getByRole('searchbox', { name: 'Search', exact: true }).fill('query');\n"
        "  await expect(page.getByRole('searchbox', { name: 'Search', exact: true })).toBeVisible();\n"
        "});\n"
    )
    spec_file = tmp_path / "modal.spec.ts"
    spec_file.write_text(orig_spec, encoding="utf-8")

    ab_calls = 0

    def _mock_ablation(_p: Path) -> dict[str, Any]:
        nonlocal ab_calls
        ab_calls += 1
        if ab_calls == 1:
            return {
                "verdict": "INFRA_ERROR",
                "error_type": "INFRA_ERROR",
                "post_hardening_score": 0.0,
                "killed_count": 0,
                "mutants_run": 0,
                "raw_gate_report": {
                    "files": [
                        {
                            "ablation": {
                                "verdict": "BASELINE_FAILED",
                                "tests": [
                                    {
                                        "error": "TimeoutError: locator.fill: Timeout 25000ms exceeded.\nwaiting for getByRole('searchbox')"
                                    }
                                ],
                            }
                        }
                    ]
                },
            }
        return {"verdict": "KILLED", "killed_count": 2, "mutants_run": 2, "post_hardening_score": 1.0}

    res = run_v4_verify_and_repair_loop(
        spec_file,
        out_dir=tmp_path,
        origin_url="http://127.0.0.1:9999",
        use_auth=False,
        verify_ablation=True,
        max_mutations=4,
        reset_state_cmd=None,
        env_values=None,
        trace_payload={"planned_contract": {"raw_goal": "Open search modal and type query."}},
        max_repair_rounds=2,
        repair_llm_callable=lambda _p: json.dumps({"diagnosis": "Wait for modal readiness", "updated_spec": repaired_spec}),
        playwright_runner=lambda _p: {"passed": True, "returncode": 0, "stdout": "1 passed", "stderr": ""},
        ablation_runner=_mock_ablation,
    )
    assert res["exit_code"] == 0
    assert res["verdict"] == "PASSED"
    assert res["repair_rounds_used"] == 1
    assert ab_calls == 2


def test_v533_url_matches_non_empty_signals_and_already_at_destination() -> None:
    """Verify url_matches never keeps expected_signals=[] and binds cleanly when prior subgoal already reached destination."""
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import XRaySnapshot
    from agents.planner_v4 import _sanitize_planned_payload

    sanitized = _sanitize_planned_payload(
        {
            "subgoals": [
                {
                    "id": "SG-2",
                    "order": 2,
                    "kind": "navigate",
                    "intent": "Open the Billing Overview guide",
                    "postconditions": [
                        {
                            "id": "PC-2",
                            "kind": "url_matches",
                            "description": "Navigated to the Billing Overview page",
                            "expected_signals": [],
                            "required": True,
                            "immutable": True,
                        }
                    ],
                }
            ]
        },
        raw_goal="Search for Billing Overview and open the guide page.",
        start_url="http://127.0.0.1:9999/",
        auth_profile=None,
        reset_state_cmd=None,
    )
    sigs = sanitized["subgoals"][0]["postconditions"][0]["expected_signals"]
    assert len(sigs) >= 1
    assert "billing" in sigs

    pc = Postcondition(
        id="PC-2",
        kind="url_matches",
        description="Navigated to the Billing Overview page",
        expected_signals=sigs,
    )
    # 1. Prior subgoal already landed on matching destination URL (snapshot.url == subgoal_start_url) -> MUST bind cleanly
    dest_snap = XRaySnapshot(url="http://127.0.0.1:9999/docs/billing_overview", title="Billing", viewport=(1280, 720))
    ev_ok = asyncio.run(
        _bind_postcondition_evidence(
            None,
            pc,
            dest_snap,
            [],
            [],
            {},
            subgoal_start_url="http://127.0.0.1:9999/docs/billing_overview",
            steps_recorded=0,
        )
    )
    assert ev_ok is not None
    assert ev_ok["kind"] == "url_matches"

    # 2. Still on landing root `/` (non-matching) -> MUST fail closed (None)
    root_snap = XRaySnapshot(url="http://127.0.0.1:9999/", title="Home", viewport=(1280, 720))
    ev_root = asyncio.run(
        _bind_postcondition_evidence(
            None,
            pc,
            root_snap,
            [],
            [],
            {},
            subgoal_start_url="http://127.0.0.1:9999/",
            steps_recorded=0,
        )
    )
    assert ev_root is None


def test_v533_text_visible_multi_node_delta_disambiguation_vs_static_reject() -> None:
    """Verify text_visible with 3 matching nodes disambiguates to post-action delta node, and rejects static-only nav link."""
    from playwright.async_api import async_playwright
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import capture_xray_snapshot

    async def _run() -> None:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                # 1. Pre-existing static nav link ONLY, zero actions & zero delta -> MUST fail closed
                await page.set_content(
                    """<!doctype html><html><body>
                      <nav><a href="/tag/ml">ml</a></nav>
                      <main><h1>Home Feed</h1></main>
                    </body></html>"""
                )
                snap_before = await capture_xray_snapshot(page)
                pc = Postcondition(
                    id="PC-1",
                    kind="text_visible",
                    description="ml filter is visible",
                    expected_signals=["ml"],
                )
                ev_static = await _bind_postcondition_evidence(
                    page,
                    pc,
                    snap_before,
                    [],
                    [],
                    {},
                    steps_recorded=0,
                    subgoal_added_keys=set(),
                )
                assert ev_static is None, f"Should reject pre-existing static nav link with 0 delta, got {ev_static}"

                # 2. Post-action DOM delta adds 2 matching listitems in <main> (3 total 'ml' nodes on page!) -> MUST disambiguate cleanly
                await page.set_content(
                    """<!doctype html><html><body>
                      <nav><a href="/tag/ml">ml</a></nav>
                      <main>
                        <ul>
                          <li>Active: ml</li>
                          <li>ml</li>
                        </ul>
                      </main>
                    </body></html>"""
                )
                snap_after = await capture_xray_snapshot(page)
                before_keys = {e.stable_key for e in snap_before.elements}
                added_keys = {e.stable_key for e in snap_after.elements if e.stable_key not in before_keys}
                ev_delta = await _bind_postcondition_evidence(
                    page,
                    pc,
                    snap_after,
                    [],
                    [],
                    {},
                    steps_recorded=1,
                    subgoal_added_keys=added_keys,
                )
                assert ev_delta is not None, f"Failed to disambiguate multi-node delta; aria=\n{snap_after.aria_snapshot}"
                assert ev_delta["locator_spec"]
            finally:
                await browser.close()

    asyncio.run(_run())


def test_v533_bot_wall_captcha_fast_fail_and_no_false_positive_on_login(tmp_path: Path) -> None:
    """Verify CAPTCHA challenge triggers immediate BOT_WALL_BLOCKED exit in 0 actions and normal login does not."""
    from agents.explorer_v2.tao_runner import _detect_bot_wall_challenge

    # 1. Zero false positive on normal login/form page
    normal_login_aria = '- heading "Sign In" [level=1]\n- textbox "Username"\n- textbox "Password"\n- button "Log in"'
    assert _detect_bot_wall_challenge(normal_login_aria, "Sign In") is None

    # 2. Live CAPTCHA page -> immediate BOT_WALL_BLOCKED with 0 actions and accurate failure_autopsy.json
    class _CaptchaServer:
        def __init__(self) -> None:
            self._server: ThreadingHTTPServer | None = None

        def start(self) -> str:
            class H(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    body = (
                        b'<!doctype html><html><head><title>Security Check</title></head><body>'
                        b'<p>Enter the characters seen in the image below:</p>'
                        b'<img alt="CAPTCHA image challenge" src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" />'
                        b'<label for="ans">Answer</label><input id="ans" />'
                        b'<button>Submit</button></body></html>'
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
            h, p = self._server.server_address
            threading.Thread(target=self._server.serve_forever, daemon=True).start()
            return f"http://{h}:{p}"

        def stop(self) -> None:
            if self._server:
                self._server.shutdown()
                self._server.server_close()

    srv = _CaptchaServer()
    base_url = srv.start()
    try:
        contract = TestContract(
            contract_id="CT-BOTWALL",
            title="Search catalog",
            raw_goal="Search for widgets and open the first result.",
            start_url=f"{base_url}/",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="act",
                    intent="Search for widgets",
                    max_actions=5,
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="Widgets result visible",
                            expected_signals=["widgets"],
                        )
                    ],
                )
            ],
        )
        cfile = tmp_path / "botwall.yaml"
        cfile.write_text(contract.to_yaml_str(), encoding="utf-8")
        out_root = tmp_path / "run_botwall"
        rc, summary = asyncio.run(
            run_v4_pipeline(
                contract_path=cfile,
                output_root=out_root,
                decider=lambda _ctx: (_ for _ in ()).throw(AssertionError("Decider should NEVER be called on CAPTCHA page!")),
                max_repair_rounds=2,
            )
        )
        assert rc == 2
        assert summary["verdict"] == "BOT_WALL_BLOCKED"
        assert summary["steps_executed"] == 0
        assert summary["repair_rounds_used"] == 0
        autopsy = json.loads((out_root / "failure_autopsy.json").read_text(encoding="utf-8"))
        assert autopsy["status"] == "FAILED"
        assert autopsy["first_failed_agent"] == "INIT_LISTENER"
        assert autopsy["failure_code"] == "BOT_WALL_BLOCKED"
        assert "CAPTCHA image challenge" in (autopsy.get("observed_aria_excerpt") or "")
    finally:
        srv.stop()


def test_v540_portable_gate_resolver_zero_hardcoded_drive_letters(monkeypatch: Any, tmp_path: Path) -> None:
    """Verify portable Gate CLI resolution (env override -> relative sibling -> npx fallback) with zero hardcoded D:\\ paths."""
    from validators import standalone_ablation_gate as sag

    src_text = Path(sag.__file__).read_text(encoding="utf-8")
    assert "D:\\Downloads" not in src_text
    assert "D:/Downloads" not in src_text

    # 1. Explicit env override takes top priority
    fake_cli = tmp_path / "cli.js"
    fake_cli.write_text("// stub", encoding="utf-8")
    monkeypatch.setenv("PLAYWRIGHT_ABLATION_GATE_CLI", str(fake_cli))
    cmd_env, resolved_env = sag.build_standalone_gate_command(tmp_path / "a.spec.ts", project="chromium")
    assert resolved_env == fake_cli.resolve()
    assert cmd_env[0] == "node" and str(fake_cli.resolve()) in cmd_env
    assert "--project" in cmd_env and "chromium" in cmd_env

    # 2. Fallback to `npx --yes playwright-ablation-gate` when neither env nor sibling exists
    monkeypatch.delenv("PLAYWRIGHT_ABLATION_GATE_CLI", raising=False)
    monkeypatch.setattr(sag, "REPO_ROOT", tmp_path / "isolated" / "repo")
    cmd_npx, resolved_npx = sag.build_standalone_gate_command(tmp_path / "a.spec.ts")
    assert resolved_npx is None
    assert cmd_npx[0] in ("npx", "npx.cmd")
    assert "--yes" in cmd_npx and "playwright-ablation-gate" in cmd_npx


def test_v540_post_strip_url_matches_fallback_and_element_state_alt_delta() -> None:
    """Verify url_matches post-strip fallback extracts slug tokens and element_state iterates past an unresolvable node."""
    from playwright.async_api import async_playwright
    from agents.explorer_v2.tao_runner import _bind_postcondition_evidence
    from agents.explorer_v2.xray_observer import capture_xray_snapshot
    from agents.planner_v4 import _sanitize_planned_payload

    # 1. Post-strip fallback: fabricated signal stripped -> extracts concrete slug tokens on order > 1 non-auth subgoal
    sanitized = _sanitize_planned_payload(
        {
            "subgoals": [
                {
                    "id": "SG-2",
                    "order": 2,
                    "kind": "navigate",
                    "intent": "Open the Inventory Summary guide",
                    "postconditions": [
                        {
                            "id": "PC-2",
                            "kind": "url_matches",
                            "description": "URL matches the Inventory Summary page",
                            "expected_signals": ["/fabricated-unseen-route"],
                            "required": True,
                            "immutable": True,
                        }
                    ],
                }
            ]
        },
        raw_goal="Search for Inventory Summary and open the page.",
        start_url="http://127.0.0.1:9999/",
        auth_profile=None,
        reset_state_cmd=None,
    )
    sigs = sanitized["subgoals"][0]["postconditions"][0]["expected_signals"]
    assert "inventory" in sigs and "summary" in sigs

    # 2. element_state with expected_signals==[] iterates past unresolvable duplicate button to valid delta heading
    async def _run() -> None:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            try:
                await page.set_content(
                    """<!doctype html><html><body>
                      <main>
                        <h1>Workspace Overview</h1>
                        <button>Action</button>
                        <button>Action</button>
                      </main>
                    </body></html>"""
                )
                snap = await capture_xray_snapshot(page)
                dup_btn = next(e for e in snap.elements if e.role == "button")
                added_keys = {e.stable_key for e in snap.elements}
                pc = Postcondition(
                    id="PC-1",
                    kind="element_state",
                    description="Overview view is loaded",
                    expected_signals=[],
                )
                # Cite the unresolvable duplicate button first -> must iterate to the valid heading delta node
                ev = await _bind_postcondition_evidence(
                    page,
                    pc,
                    snap,
                    [dup_btn.node_id],
                    [],
                    {},
                    steps_recorded=1,
                    subgoal_start_url="http://127.0.0.1:9999/login",
                    subgoal_added_keys=added_keys,
                )
                assert ev is not None
                assert ev["role"] == "heading"
            finally:
                await browser.close()

    asyncio.run(_run())


def test_v540_truncated_decider_json_recovers_on_single_retry(tmp_path: Path) -> None:
    """Verify TAORunner retries once when the decider raises JSONDecodeError on truncated JSON."""

    class _OkApp:
        def __init__(self) -> None:
            self._server: ThreadingHTTPServer | None = None

        def start(self) -> str:
            class H(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    body = b"<!doctype html><html><body><h1>Ready</h1></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
            h, p = self._server.server_address
            threading.Thread(target=self._server.serve_forever, daemon=True).start()
            return f"http://{h}:{p}"

        def stop(self) -> None:
            if self._server:
                self._server.shutdown()
                self._server.server_close()

    srv = _OkApp()
    base_url = srv.start()
    calls = 0

    def _flaky_json_decider(_ctx: TAODeciderContext) -> TAOAction:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise json.JSONDecodeError("Unterminated string", '{"action":"subgoal_d', 19)
        return TAOAction(action="subgoal_done", reason="recovered after retry")

    try:
        contract = TestContract(
            contract_id="CT-JSON-RETRY",
            title="Verify Ready heading",
            raw_goal="Confirm Ready heading is visible.",
            start_url=f"{base_url}/",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="assert",
                    intent="Confirm Ready heading",
                    max_actions=3,
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="Ready is visible",
                            expected_signals=["Ready"],
                        )
                    ],
                )
            ],
        )
        cfile = tmp_path / "retry.yaml"
        cfile.write_text(contract.to_yaml_str(), encoding="utf-8")
        rc, summary = asyncio.run(
            run_v4_pipeline(
                contract_path=cfile,
                output_root=REPO_ROOT / "qa-artifacts" / "_pytest_v540_json_retry",
                decider=_flaky_json_decider,
                max_repair_rounds=0,
            )
        )
        assert rc == 0, f"Expected recovery after 1 JSON retry, got {summary}"
        assert calls == 2
    finally:
        srv.stop()


def test_v550_baseline_failed_error_mapping_ansi_strip_and_mcp_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify BASELINE_FAILED populates clean ANSI-stripped error, v4_verdict embeds failure_autopsy/contract_title, and MCP forwards project/base_url/storage_state_path."""
    import mcp_server
    from validators.standalone_ablation_gate import map_standalone_gate_report

    # 1. BASELINE_FAILED extracts ANSI-stripped test error instead of blank INFRA_ERROR
    mapped = map_standalone_gate_report(
        {
            "mode": "full",
            "passed": False,
            "exitCode": 2,
            "files": [
                {
                    "file": str(tmp_path / "sample.spec.ts"),
                    "ast": {"passed": True, "violations": []},
                    "ablation": {
                        "verdict": "BASELINE_FAILED",
                        "tests": [
                            {
                                "title": "search flow",
                                "verdict": "BASELINE_FAILED",
                                "error": "\x1b[31mError:\x1b[39m expect(locator).toBeVisible() failed (Timeout 10000ms)",
                            }
                        ],
                        "output": "\x1b[1m1 failed\x1b[0m",
                    },
                }
            ],
        },
        returncode=2,
        spec_name="sample.spec.ts",
    )
    assert mapped["verdict"] == "INFRA_ERROR"
    assert mapped["error_type"] == "BASELINE_FAILED"
    assert "BASELINE_FAILED:" in mapped["error"]
    assert "expect(locator).toBeVisible() failed (Timeout 10000ms)" in mapped["error"]
    assert "\x1b[" not in mapped["error"]

    # 2. MCP verify_playwright_spec forwards project, base_url, and storage_state_path
    captured: dict[str, Any] = {}

    def _fake_gate(spec_path: Path, **kwargs: Any) -> dict[str, Any]:
        captured["spec_path"] = spec_path
        captured.update(kwargs)
        return {
            "verdict": "KILLED",
            "ast_passed": True,
            "ast_violations": [],
            "post_hardening_score": 1.0,
            "killed_count": 2,
            "mutants_run": 2,
            "survived_mutations": [],
        }

    monkeypatch.setattr(mcp_server, "run_standalone_ablation_gate", _fake_gate)
    res = mcp_server.verify_playwright_spec(
        str(tmp_path / "sample.spec.ts"),
        max_mutations=6,
        baseline_retries=2,
        project="chromium",
        base_url="http://127.0.0.1:4173",
        storage_state_path=".auth/demo.json",
    )
    assert res["verdict"] == "KILLED"
    assert captured["project"] == "chromium"
    assert captured["base_url"] == "http://127.0.0.1:4173"
    assert captured["storage_state_path"] == ".auth/demo.json"


def test_v550_v4_verdict_embeds_failure_autopsy_and_contract_title(tmp_path: Path) -> None:
    """Verify v4_verdict.json embeds contract_title and failure_autopsy summary on pre-codegen failure."""
    class _App:
        def __init__(self) -> None:
            self._server: ThreadingHTTPServer | None = None

        def start(self) -> str:
            class H(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    body = b"<!doctype html><html><body><h1>Empty</h1></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
            h, p = self._server.server_address
            threading.Thread(target=self._server.serve_forever, daemon=True).start()
            return f"http://{h}:{p}"

        def stop(self) -> None:
            if self._server:
                self._server.shutdown()
                self._server.server_close()

    srv = _App()
    base_url = srv.start()
    try:
        contract = TestContract(
            contract_id="CT-EMBED",
            title="Embedded Autopsy Contract",
            raw_goal="Confirm MissingBadge is visible.",
            start_url=f"{base_url}/",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="assert",
                    intent="Check MissingBadge",
                    max_actions=1,
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="MissingBadge is visible",
                            expected_signals=["MissingBadge"],
                        )
                    ],
                )
            ],
        )
        cfile = tmp_path / "embed.yaml"
        cfile.write_text(contract.to_yaml_str(), encoding="utf-8")
        out_root = tmp_path / "run_embed"
        rc, _ = asyncio.run(
            run_v4_pipeline(
                contract_path=cfile,
                output_root=out_root,
                decider=lambda _ctx: TAOAction(action="subgoal_done", reason="done"),
                max_repair_rounds=0,
            )
        )
        assert rc == 2
        verdict = json.loads((out_root / "v4_verdict.json").read_text(encoding="utf-8"))
        assert verdict["contract_title"] == "Embedded Autopsy Contract"
        assert verdict["failure_autopsy"]["status"] == "FAILED"
        assert verdict["failure_autopsy"]["first_failed_agent"] == "POSTCONDITION_BINDER"
        assert verdict["failure_autopsy"]["failure_code"] == "PC_TEXT_BIND_MISMATCH"
        assert verdict["failure_autopsy"]["owner_code"] == "tao_runner.py::_bind_postcondition_evidence"
    finally:
        srv.stop()





