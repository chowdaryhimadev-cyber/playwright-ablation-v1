"""Milestone 2 E2E verification suite: local stateful SQLite web app + real Chromium + ts_emitter + AST + Playwright + frozen ablation gate."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.async_api import Page, async_playwright

from agents.explorer_v2.tao_runner import TAOAction, TAODeciderContext, TAORunner
from agents.explorer_v2.xray_observer import (
    capture_xray_snapshot,
    compute_xray_diff,
    format_for_llm,
    resolve_xray_locator,
)
from agents.planner_v4 import load_contract, plan_contract_from_goal
from schemas.execution_plan import Postcondition, SubGoal, TestContract
from utils.v4_contract_compiler import (
    audit_v4_contract_coverage,
    compile_tao_trace_to_ir,
    emit_and_validate_v4_ir,
)
from validators.standalone_ablation_gate import run_standalone_ablation_gate

REPO_ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def _chromium_page() -> AsyncIterator[Page]:
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1280, "height": 720})
        page = await context.new_page()
        try:
            yield page
        finally:
            await context.close()
            await browser.close()


# ======================================================================
# In-Process Local Stateful HTTP + SQLite Web App (Zero External Internet)
# ======================================================================


class _StatefulSQLiteApp:
    """Realistic stateful app with cookie auth, collapsed menu, icon-only button, unique SQLite slug, and fault toggle."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.break_close = False
        self._lock = threading.Lock()
        self._init_db()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _init_db(self) -> None:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS projects (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL UNIQUE,
                        status TEXT NOT NULL DEFAULT 'Open'
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def reset_db(self) -> None:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute("DELETE FROM projects")
                conn.commit()
            finally:
                conn.close()

    def query_projects(self) -> list[tuple[int, str, str]]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path))
            try:
                return conn.execute("SELECT id, name, status FROM projects ORDER BY id").fetchall()
            finally:
                conn.close()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _make_handler(self):
        app = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _is_authed(self) -> bool:
                cookie = self.headers.get("Cookie", "")
                return "sid=valid_session" in cookie

            def _send_html(self, status: int, html: str, extra_headers: dict[str, str] | None = None) -> None:
                body = html.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                path = parsed.path

                if path == "/api/_fault":
                    qs = parse_qs(parsed.query)
                    app.break_close = qs.get("break_close", ["0"])[0] == "1"
                    self._send_json(200, {"break_close": app.break_close})
                    return

                if path == "/login":
                    self._send_html(200, self._render_login(error=""))
                    return

                if path == "/guards":
                    self._send_html(
                        200,
                        """<!DOCTYPE html>
                        <html><head><title>Guards Fixture</title></head>
                        <body style="padding:24px;">
                          <main>
                            <a href="#docs">Documentation Link</a>
                            <button id="dead-btn" onclick="void 0">Dead Noop Button</button>
                          </main>
                        </body></html>""",
                    )
                    return

                if not self._is_authed():
                    self.send_response(302)
                    self.send_header("Location", "/login")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if path == "/":
                    rows = app.query_projects()
                    items_html = "".join(
                        f'<li><a href="/projects/{r[0]}">{r[1]}</a> ({r[2]})</li>' for r in rows
                    )
                    self._send_html(
                        200,
                        f"""<!DOCTYPE html>
                        <html><head><title>Workspace Dashboard</title></head>
                        <body style="margin:0;padding:16px;font-family:sans-serif;">
                          <header style="display:flex;align-items:center;gap:12px;height:48px;">
                            <nav><a href="/">Dashboard</a></nav>
                            <button id="plus-trigger" aria-haspopup="menu" aria-expanded="false" onclick="toggleMenu()">+</button>
                            <div id="plus-menu" role="menu" style="display:none;">
                              <a href="/projects/new" role="menuitem">New Project</a>
                            </div>
                          </header>
                          <main style="margin-top:20px;">
                            <h1>Workspace Overview</h1>
                            <button class="icon-btn lucide-trash" style="width:36px;height:36px;" onclick="runIconAction()"></button>
                            <div id="icon-status" role="status">Ready</div>
                            <ul id="project-list">{items_html}</ul>
                          </main>
                          <script>
                            function toggleMenu() {{
                              const btn = document.getElementById('plus-trigger');
                              const menu = document.getElementById('plus-menu');
                              const open = menu.style.display === 'none';
                              menu.style.display = open ? 'block' : 'none';
                              btn.setAttribute('aria-expanded', open ? 'true' : 'false');
                            }}
                            function runIconAction() {{
                              document.getElementById('icon-status').textContent = 'Icon action executed';
                            }}
                          </script>
                        </body></html>""",
                    )
                    return

                if path == "/projects/new":
                    self._send_html(
                        200,
                        """<!DOCTYPE html>
                        <html><head><title>New Project</title></head>
                        <body style="padding:24px;font-family:sans-serif;">
                          <main>
                            <h1>Create New Project</h1>
                            <form onsubmit="submitProject(event)">
                              <label for="proj-name">Project Name</label>
                              <input id="proj-name" name="name" type="text" required />
                              <button type="submit">Create Project</button>
                            </form>
                            <div id="create-err" role="alert" style="display:none;"></div>
                          </main>
                          <script>
                            async function submitProject(e) {
                              e.preventDefault();
                              const name = document.getElementById('proj-name').value.trim();
                              const res = await fetch('/api/projects', {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({ name })
                              });
                              const data = await res.json();
                              if (res.status === 201) {
                                window.location.href = '/projects/' + data.id;
                              } else {
                                const err = document.getElementById('create-err');
                                err.textContent = data.error || 'Creation failed';
                                err.style.display = 'block';
                              }
                            }
                          </script>
                        </body></html>""",
                    )
                    return

                if path.startswith("/projects/"):
                    try:
                        pid = int(path.split("/projects/", 1)[1].strip("/"))
                    except ValueError:
                        self.send_response(404)
                        self.end_headers()
                        return
                    with app._lock:
                        conn = sqlite3.connect(str(app.db_path))
                        try:
                            row = conn.execute(
                                "SELECT id, name, status FROM projects WHERE id = ?", (pid,)
                            ).fetchone()
                        finally:
                            conn.close()
                    if not row:
                        self.send_response(404)
                        self.end_headers()
                        return
                    pid_val, pname, pstatus = row
                    btn_label = "Reopen item" if pstatus == "Closed" else "Close item"
                    self._send_html(
                        200,
                        f"""<!DOCTYPE html>
                        <html><head><title>Project {pname}</title></head>
                        <body style="padding:24px;font-family:sans-serif;">
                          <header><a href="/">Dashboard</a></header>
                          <main>
                            <h1>{pname}</h1>
                            <div role="status" data-testid="item-status">{pstatus}</div>
                            <button id="toggle-status-btn" onclick="toggleItemStatus()">{btn_label}</button>
                          </main>
                          <script>
                            async function toggleItemStatus() {{
                              const res = await fetch('/api/projects/{pid_val}/close', {{ method: 'POST' }});
                              const data = await res.json();
                              if (data.status) {{
                                document.querySelector('[data-testid="item-status"]').textContent = data.status;
                                document.getElementById('toggle-status-btn').textContent =
                                  data.status === 'Closed' ? 'Reopen item' : 'Close item';
                              }}
                            }}
                          </script>
                        </body></html>""",
                    )
                    return

                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                parsed = urlsplit(self.path)
                path = parsed.path
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""

                if path == "/login":
                    form = parse_qs(raw_body.decode("utf-8", errors="replace"))
                    user = (form.get("username") or [""])[0]
                    pw = (form.get("password") or [""])[0]
                    if user == "operator" and pw == "ValidPass123!":
                        self.send_response(303)
                        self.send_header("Set-Cookie", "sid=valid_session; Path=/")
                        self.send_header("Location", "/")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    else:
                        self._send_html(200, self._render_login(error="Invalid credentials"))
                    return

                if not self._is_authed():
                    self._send_json(401, {"error": "unauthorized"})
                    return

                if path == "/api/projects":
                    time.sleep(0.20)
                    payload = json.loads(raw_body.decode("utf-8"))
                    name = str(payload.get("name") or "").strip()
                    if not name:
                        self._send_json(400, {"error": "Name required"})
                        return
                    with app._lock:
                        conn = sqlite3.connect(str(app.db_path))
                        try:
                            cur = conn.execute(
                                "INSERT INTO projects(name, status) VALUES (?, 'Open')", (name,)
                            )
                            conn.commit()
                            new_id = cur.lastrowid
                        except sqlite3.IntegrityError:
                            self._send_json(409, {"error": "Duplicate project name"})
                            return
                        finally:
                            conn.close()
                    self._send_json(201, {"id": new_id, "name": name, "status": "Open"})
                    return

                if path.startswith("/api/projects/") and path.endswith("/close"):
                    pid_str = path[len("/api/projects/") : -len("/close")].strip("/")
                    pid = int(pid_str)
                    if app.break_close:
                        # Intentional silent bug: returns 200 OK without closing the item in DB!
                        self._send_json(200, {"id": pid, "status": "Open"})
                        return
                    with app._lock:
                        conn = sqlite3.connect(str(app.db_path))
                        try:
                            conn.execute("UPDATE projects SET status = 'Closed' WHERE id = ?", (pid,))
                            conn.commit()
                        finally:
                            conn.close()
                    self._send_json(200, {"id": pid, "status": "Closed"})
                    return

                self.send_response(404)
                self.end_headers()

            def _render_login(self, error: str) -> str:
                err_html = f'<div role="alert">{error}</div>' if error else ""
                return f"""<!DOCTYPE html>
                <html><head><title>Sign In</title></head>
                <body style="padding:24px;font-family:sans-serif;">
                  <main>
                    <h1>Operator Sign In</h1>
                    {err_html}
                    <form method="POST" action="/login">
                      <label for="username">Username</label>
                      <input id="username" name="username" type="text" required />
                      <label for="password">Password</label>
                      <input id="password" name="password" type="password" required />
                      <button type="submit">Sign In</button>
                    </form>
                  </main>
                </body></html>"""

        return _Handler


def _build_e2e_contract(start_url: str) -> TestContract:
    return TestContract(
        contract_id="CT-V4-STATEFUL-01",
        title="Invalid login recovery, unique project creation, close and reload persistence",
        start_url=start_url,
        raw_goal=(
            "Attempt invalid login and verify error, sign in with valid credentials, "
            "open '+' menu and create unique project, close item, reload and verify Closed persists."
        ),
        subgoals=[
            SubGoal(
                id="SG-1",
                order=1,
                kind="auth",
                intent="Submit invalid password and verify authentication error banner",
                inputs={"username": "operator", "password": "${ENV:TEST_INVALID_PASSWORD}"},
                postconditions=[
                    Postcondition(
                        id="PC-1",
                        kind="error_displayed",
                        description="Invalid credentials alert is displayed",
                        expected_signals=["Invalid credentials"],
                        required=True,
                        immutable=True,
                    )
                ],
                max_actions=4,
            ),
            SubGoal(
                id="SG-2",
                order=2,
                kind="auth",
                intent="Sign in with valid operator credentials and reach dashboard",
                inputs={"username": "operator", "password": "${ENV:TEST_PASSWORD}"},
                postconditions=[
                    Postcondition(
                        id="PC-2",
                        kind="url_matches",
                        description="Browser redirects to root workspace dashboard",
                        expected_signals=["/"],
                        required=True,
                        immutable=True,
                    )
                ],
                max_actions=4,
            ),
            SubGoal(
                id="SG-3",
                order=3,
                kind="act",
                intent="Open collapsed '+' menu, navigate to New Project, and create unique project",
                inputs={"project_name": "proj-{{unique_slug}}"},
                postconditions=[
                    Postcondition(
                        id="PC-3",
                        kind="network_status",
                        description="Project creation POST returns 201 Created",
                        expected_signals=["POST", "201"],
                        required=True,
                        immutable=True,
                    ),
                    Postcondition(
                        id="PC-4",
                        kind="text_visible",
                        description="Created unique project heading is displayed",
                        expected_signals=["proj-{{unique_slug}}"],
                        required=True,
                        immutable=True,
                    ),
                ],
                max_actions=5,
            ),
            SubGoal(
                id="SG-4",
                order=4,
                kind="act",
                intent="Close the project item and verify Closed status badge",
                postconditions=[
                    Postcondition(
                        id="PC-5",
                        kind="text_visible",
                        description="Status badge transitions to Closed",
                        expected_signals=["Closed"],
                        required=True,
                        immutable=True,
                    )
                ],
                max_actions=3,
            ),
            SubGoal(
                id="SG-5",
                order=5,
                kind="reload_verify",
                intent="Reload page and verify Closed status persists from SQLite",
                postconditions=[
                    Postcondition(
                        id="PC-6",
                        kind="entity_persisted",
                        description="Closed status persists after full page reload",
                        expected_signals=["Closed"],
                        required=True,
                        immutable=True,
                    )
                ],
                max_actions=2,
            ),
        ],
    ).validate_contract()


def _scripted_e2e_decider(ctx: TAODeciderContext) -> TAOAction:
    """Deterministic scripted decider operating strictly on XRaySnapshot node_ids (zero LLM calls)."""
    by_name = {el.name: el for el in ctx.snapshot.elements}
    sg = ctx.subgoal.id
    step = ctx.step_in_subgoal

    if sg == "SG-1":
        if step == 0:
            return TAOAction(action="fill", node_id=by_name["Username"].node_id, value="operator")
        if step == 1:
            return TAOAction(action="fill", node_id=by_name["Password"].node_id, value="${ENV:TEST_INVALID_PASSWORD}")
        if step == 2:
            return TAOAction(action="click", node_id=by_name["Sign In"].node_id)
        alert = next(el for el in ctx.snapshot.elements if el.role == "alert")
        return TAOAction(action="subgoal_done", evidence_node_ids=[alert.node_id], reasoning="Error alert visible")

    if sg == "SG-2":
        if step == 0:
            return TAOAction(action="fill", node_id=by_name["Username"].node_id, value="operator")
        if step == 1:
            return TAOAction(action="fill", node_id=by_name["Password"].node_id, value="${ENV:TEST_PASSWORD}")
        if step == 2:
            return TAOAction(action="click", node_id=by_name["Sign In"].node_id)
        return TAOAction(action="subgoal_done", evidence_node_ids=[], reasoning="Redirected to dashboard root")

    if sg == "SG-3":
        if step == 0:
            # Verify collapsed menu item is hidden before '+' is clicked!
            assert "New Project" not in by_name
            return TAOAction(action="click", node_id=by_name["+"].node_id)
        if step == 1:
            assert "New Project" in by_name
            return TAOAction(action="click", node_id=by_name["New Project"].node_id)
        if step == 2:
            return TAOAction(action="fill", node_id=by_name["Project Name"].node_id, value="proj-{{unique_slug}}")
        if step == 3:
            return TAOAction(action="click", node_id=by_name["Create Project"].node_id)
        h1 = next(el for el in ctx.snapshot.elements if el.role == "heading" and el.name.startswith("proj-"))
        return TAOAction(action="subgoal_done", evidence_node_ids=[h1.node_id], reasoning="Unique project created")

    if sg == "SG-4":
        if step == 0:
            return TAOAction(action="click", node_id=by_name["Close item"].node_id)
        status_el = next(el for el in ctx.snapshot.elements if el.role == "status" and "Closed" in el.name)
        return TAOAction(action="subgoal_done", evidence_node_ids=[status_el.node_id], reasoning="Item closed")

    if sg == "SG-5":
        if step == 0:
            return TAOAction(action="reload")
        status_el = next(el for el in ctx.snapshot.elements if el.role == "status" and "Closed" in el.name)
        return TAOAction(action="subgoal_done", evidence_node_ids=[status_el.node_id], reasoning="Closed persisted")

    return TAOAction(action="subgoal_blocked", reason=f"Unexpected subgoal {sg}")


# ======================================================================
# TEST 1: Icon-Only Fallback Locator Click + Dense-Page Cap
# ======================================================================


@pytest.mark.asyncio
async def test_v4_icon_fallback_locator_click_and_dense_cap(tmp_path: Path):
    app = _StatefulSQLiteApp(tmp_path / "icon_test.db")
    try:
        async with _chromium_page() as page:
            # Log in first to reach dashboard with <button class="icon-btn lucide-trash">
            await page.goto(f"{app.base_url}/login")
            await page.get_by_label("Username").fill("operator")
            await page.get_by_label("Password").fill("ValidPass123!")
            await page.get_by_role("button", name="Sign In").click()
            await page.wait_for_url(f"{app.base_url}/")

            snap = await capture_xray_snapshot(page)
            trash_el = next(el for el in snap.elements if el.name == "trash")
            assert trash_el.name_source == "icon_class"
            assert trash_el.locator_hint.startswith("css=")
            assert "role=button[name=" not in trash_el.locator_hint

            # Live-verify and click via resolve_xray_locator (must NOT fail getByRole!)
            loc, spec = await resolve_xray_locator(page, trash_el)
            assert spec.startswith("css=")
            await loc.click()
            assert await page.text_content("#icon-status") == "Icon action executed"

            # Dense 120-element table + modal + alert + diff truncation test
            rows_html = "".join(
                f'<tr><td><a href="#r{i}">Row Link {i}</a></td></tr>' for i in range(1, 121)
            )
            dense_html = f"""<!DOCTYPE html>
            <html><head><title>Dense SaaS Table</title></head>
            <body style="margin:0;padding:8px;">
              <main>
                <div role="alert" id="top-alert">Quota Warning</div>
                <table><tbody>{rows_html}</tbody></table>
              </main>
              <dialog open style="position:fixed;top:20px;right:20px;">
                <button id="modal-ok">Approve Now</button>
              </dialog>
            </body></html>"""
            await page.set_content(dense_html)
            dense_before = await capture_xray_snapshot(page)
            await page.evaluate(
                "() => { const a = document.getElementById('top-alert'); a.textContent = 'Quota Critical'; }"
            )
            dense_after = await capture_xray_snapshot(page)
            dense_diff = compute_xray_diff(dense_before, dense_after)

            rendered = format_for_llm(dense_after, dense_diff, max_elements=20)
            assert '"Approve Now"' in rendered
            assert '"Quota Critical"' in rendered
            assert "omitted in main" in rendered
            assert len(dense_after.elements) > 20
    finally:
        app.close()


# ======================================================================
# TEST 2: Full End-to-End TAO -> Compile -> AST -> Repeat Run (No DB Wipe) -> Per-Action Ablation
# ======================================================================


@pytest.mark.asyncio
async def test_v4_tao_end_to_end_compile_repeat_run_and_per_action_ablation(tmp_path: Path):
    app = _StatefulSQLiteApp(tmp_path / "e2e_state.db")
    try:
        # Verify both Planner paths (YAML direct load + 1-shot mocked LLM planner)
        contract_obj = _build_e2e_contract(f"{app.base_url}/login")
        yaml_file = tmp_path / "contract.yaml"
        yaml_file.write_text(contract_obj.to_yaml_str(), encoding="utf-8")
        loaded_contract = load_contract(yaml_file)
        assert loaded_contract == contract_obj

        planned_contract = plan_contract_from_goal(
            contract_obj.raw_goal,
            contract_obj.start_url,
            llm_callable=lambda _prompt: json.dumps(contract_obj.to_yaml_dict()),
        )
        assert planned_contract.contract_id == contract_obj.contract_id

        env_vals = {
            "TEST_PASSWORD": "ValidPass123!",
            "TEST_INVALID_PASSWORD": "WrongPassword999!",
        }

        # Execute Scoped TAO Runner in real headless Chromium
        runner = TAORunner(decider=_scripted_e2e_decider, env_values=env_vals, quiet_ms=150)
        async with _chromium_page() as page:
            trace = await runner.run(page, loaded_contract)

        assert trace.all_passed is True, f"TAO failed: {trace.failure_reason}"
        assert len(trace.steps) == 12
        assert all(st == "passed" for st in trace.subgoal_statuses.values())
        assert "unique_slug" in trace.runtime_vars

        # Compile trace -> TestPlanIR -> ts_emitter.js -> ast_validator.js -> Contract Audit
        ir = compile_tao_trace_to_ir(trace)
        out_dir = REPO_ROOT / "qa-artifacts" / f"_pytest_v4_e2e_{app.port}" / "output"
        pom_path, spec_path, ast_report = emit_and_validate_v4_ir(ir, out_dir)
        assert ast_report["passed"] is True, f"AST failed: {ast_report}"

        spec_code = spec_path.read_text(encoding="utf-8")
        audit = audit_v4_contract_coverage(trace.contract, ir, spec_code, baseline_contract=loaded_contract)
        assert audit["passed"] is True, f"Contract audit failed: {audit}"
        assert audit["required_total"] == 6
        assert len(audit["covered_ids"]) == 6

        # Reset DB once post-TAO, then run Live Playwright Run 1 AND Run 2 back-to-back WITHOUT DB wipe!
        app.reset_db()
        assert len(app.query_projects()) == 0

        pw_env = os.environ.copy()
        pw_env.pop("ABLATION_RUN_ID", None)
        pw_env.update(env_vals)
        pw_env["PLAYWRIGHT_BASE_URL"] = app.base_url
        pw_env["BASE_URL"] = app.base_url
        pw_env["QA_WORKSPACE_OUTPUT"] = str(out_dir)
        pw_env["NO_AUTH"] = "1"
        pw_env["USE_AUTH"] = "0"
        npx_bin = "npx.cmd" if os.name == "nt" else "npx"

        run1 = subprocess.run(
            [npx_bin, "playwright", "test", spec_path.name, "--reporter=line"],
            cwd=str(REPO_ROOT),
            env=pw_env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert run1.returncode == 0, f"Playwright Run 1 failed:\n{run1.stdout}\n{run1.stderr}"

        # Deliberately NO DB reset before Run 2!
        run2 = subprocess.run(
            [npx_bin, "playwright", "test", spec_path.name, "--reporter=line"],
            cwd=str(REPO_ROOT),
            env=pw_env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert run2.returncode == 0, f"Playwright Run 2 failed:\n{run2.stdout}\n{run2.stderr}"

        rows_after_run2 = app.query_projects()
        assert len(rows_after_run2) == 2, f"Expected 2 distinct persisted rows, got {rows_after_run2}"
        assert len({r[1] for r in rows_after_run2}) == 2
        assert all(r[2] == "Closed" for r in rows_after_run2)

        # Real frozen playwright-ablation-gate --per-action proof
        ablation = run_standalone_ablation_gate(
            spec_path,
            per_action=True,
            max_mutations=12,
            env_extra=env_vals,
            base_url=app.base_url,
            use_auth=False,
            timeout_seconds=240,
        )
        assert ablation["verdict"] == "KILLED", f"Ablation gate did not return KILLED: {ablation}"
        assert ablation["post_hardening_score"] == 1.0
        assert ablation["survived_count"] == 0
        assert ablation["infra_count"] == 0
        assert ablation["killed_count"] == ablation["mutants_run"]
        assert ablation["total_actions_recorded"] >= 10
    finally:
        app.close()


# ======================================================================
# TEST 3: Immutable Postcondition Enforcement + Real Silent Bug Detection
# ======================================================================


@pytest.mark.asyncio
async def test_v4_contract_immutable_postcondition_and_real_bug_detection(tmp_path: Path):
    app = _StatefulSQLiteApp(tmp_path / "bug_test.db")
    try:
        contract = _build_e2e_contract(f"{app.base_url}/login")
        env_vals = {
            "TEST_PASSWORD": "ValidPass123!",
            "TEST_INVALID_PASSWORD": "WrongPassword999!",
        }
        runner = TAORunner(decider=_scripted_e2e_decider, env_values=env_vals, quiet_ms=150)
        async with _chromium_page() as page:
            trace = await runner.run(page, contract)
        assert trace.all_passed is True

        ir = compile_tao_trace_to_ir(trace)
        out_dir = REPO_ROOT / "qa-artifacts" / f"_pytest_v4_bug_{app.port}" / "output"
        _, spec_path, ast_report = emit_and_validate_v4_ir(ir, out_dir)
        assert ast_report["passed"] is True
        spec_code = spec_path.read_text(encoding="utf-8")

        # (a) Omitting a required Postcondition from spec_code fails closed in audit_v4_contract_coverage
        tampered_spec = "\n".join(line for line in spec_code.splitlines() if "[PC-5]" not in line)
        audit_fail = audit_v4_contract_coverage(trace.contract, ir, tampered_spec, baseline_contract=contract)
        assert audit_fail["passed"] is False
        assert "PC-5" in audit_fail["missing_ids"]

        # Weakening an immutable postcondition on the contract also fails closed
        weakened_contract = TestContract.from_dict(trace.contract.to_yaml_dict())
        weakened_contract.subgoals[3].postconditions[0].required = False
        audit_imm = audit_v4_contract_coverage(weakened_contract, ir, spec_code, baseline_contract=contract)
        assert audit_imm["passed"] is False
        assert any("cannot be weakened" in e for e in audit_imm["errors"])

        # (b) Enable /api/_fault?break_close=1 and verify unmodified .spec.ts fails LOUDLY!
        app.reset_db()
        app.break_close = True
        pw_env = os.environ.copy()
        pw_env.pop("ABLATION_RUN_ID", None)
        pw_env.update(env_vals)
        pw_env["PLAYWRIGHT_BASE_URL"] = app.base_url
        pw_env["BASE_URL"] = app.base_url
        pw_env["QA_WORKSPACE_OUTPUT"] = str(out_dir)
        pw_env["NO_AUTH"] = "1"
        pw_env["USE_AUTH"] = "0"
        npx_bin = "npx.cmd" if os.name == "nt" else "npx"

        bug_run = subprocess.run(
            [npx_bin, "playwright", "test", spec_path.name, "--reporter=line"],
            cwd=str(REPO_ROOT),
            env=pw_env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert bug_run.returncode != 0, "Expected unmodified spec to FAIL loudly when close bug is injected!"
        assert "Closed" in (bug_run.stdout + bug_run.stderr)
    finally:
        app.close()


# ======================================================================
# TEST 4: Zero-Delta Loop Breaker + Non-Editable Fill Guard
# ======================================================================


@pytest.mark.asyncio
async def test_v4_zero_delta_loop_breaker_and_non_editable_guard(tmp_path: Path):
    app = _StatefulSQLiteApp(tmp_path / "guard_test.db")
    try:
        contract = TestContract(
            contract_id="CT-V4-GUARDS-01",
            title="Verify non-editable fill guard and zero-delta loop breaker",
            start_url=f"{app.base_url}/guards",
            raw_goal="Attempt invalid fill on link then click dead button repeatedly.",
            subgoals=[
                SubGoal(
                    id="SG-1",
                    order=1,
                    kind="act",
                    intent="Exercise recoverable non-editable fill guard and loop breaker",
                    postconditions=[
                        Postcondition(
                            id="PC-1",
                            kind="text_visible",
                            description="Expectation that never becomes true on dead page",
                            expected_signals=["Completed"],
                            required=True,
                            immutable=True,
                        )
                    ],
                    max_actions=5,
                )
            ],
        ).validate_contract()

        turn_counter = {"n": 0}

        def _guard_decider(ctx: TAODeciderContext) -> TAOAction:
            turn_counter["n"] += 1
            by_name = {el.name: el for el in ctx.snapshot.elements}
            if turn_counter["n"] == 1:
                # Attempt illegal fill on a non-editable link -> must return recoverable feedback without crashing!
                return TAOAction(action="fill", node_id=by_name["Documentation Link"].node_id, value="illegal")
            # Repeatedly click the dead no-op button -> 2 consecutive zero-delta actions trigger loop breaker!
            return TAOAction(action="click", node_id=by_name["Dead Noop Button"].node_id)

        runner = TAORunner(decider=_guard_decider, quiet_ms=100)
        async with _chromium_page() as page:
            trace = await runner.run(page, contract)

        assert trace.all_passed is False
        assert trace.loop_breaker_triggered is True
        assert trace.subgoal_statuses["SG-1"] == "stalled"
        assert any("Rejected fill on non-editable element" in e for e in trace.recoverable_errors)
        assert any("Loop breaker" in e for e in trace.recoverable_errors)
        assert len(trace.steps) == 2
        assert all(st.has_meaningful_delta is False for st in trace.steps)
    finally:
        app.close()
