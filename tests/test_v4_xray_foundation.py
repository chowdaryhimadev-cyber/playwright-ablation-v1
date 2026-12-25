"""Milestone 1 verification suite: TestContract invariants + real headless Chromium XRayObserver tests."""

from __future__ import annotations

import threading
import time
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import AsyncIterator

import pytest
from playwright.async_api import Page, async_playwright

from agents.explorer_v2.xray_observer import (
    PageTelemetryTracker,
    capture_xray_snapshot,
    compute_xray_diff,
    format_for_llm,
)
from schemas.execution_plan import Postcondition, SubGoal, TestContract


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
# 1. TestContract / SubGoal / Postcondition Contract Invariant Tests
# ======================================================================


def _build_valid_sample_contract() -> TestContract:
    return TestContract(
        contract_id="CT-AUTH-CRUD-01",
        title="Authenticated entity creation and persistence check",
        start_url="http://127.0.0.1:8080/login",
        raw_goal="Sign in, create a record with a unique slug, and verify persistence after reload.",
        auth_profile=None,
        reset_state_cmd="python scripts/reset_db.py",
        subgoals=[
            SubGoal(
                id="SG-1",
                order=1,
                kind="auth",
                intent="Authenticate with valid operator credentials",
                inputs={
                    "username": "operator_user",
                    "password": "${ENV:TEST_PASSWORD}",
                    "api_token": "${ENV:API_ACCESS_TOKEN}",
                },
                postconditions=[
                    Postcondition(
                        id="PC-1",
                        kind="url_matches",
                        description="Browser navigates away from /login to workspace root",
                        expected_signals=["/workspace"],
                        required=True,
                        immutable=True,
                    )
                ],
                max_actions=4,
            ),
            SubGoal(
                id="SG-2",
                order=2,
                kind="act",
                intent="Create a new project record using a runtime slug",
                inputs={"project_slug": "audit-{{unique_slug}}"},
                postconditions=[
                    Postcondition(
                        id="PC-2",
                        kind="network_status",
                        description="Record creation POST succeeds with 201",
                        expected_signals=["POST", "201"],
                        required=True,
                        immutable=True,
                    ),
                    Postcondition(
                        id="PC-3",
                        kind="text_visible",
                        description="Created project slug appears in workspace header",
                        expected_signals=["audit-"],
                        required=True,
                        immutable=True,
                    ),
                ],
                max_actions=5,
            ),
            SubGoal(
                id="SG-3",
                order=3,
                kind="reload_verify",
                intent="Reload workspace and confirm entity remains persisted",
                postconditions=[
                    Postcondition(
                        id="PC-4",
                        kind="entity_persisted",
                        description="Project record remains visible after hard reload",
                        expected_signals=["audit-"],
                        required=True,
                        immutable=True,
                    )
                ],
                max_actions=2,
            ),
        ],
    )


def test_contract_roundtrip_dict_and_yaml_serialization():
    contract = _build_valid_sample_contract().validate_contract()

    as_dict = contract.to_yaml_dict()
    rehydrated_from_dict = TestContract.from_dict(as_dict)
    assert rehydrated_from_dict == contract

    as_yaml = contract.to_yaml_str()
    rehydrated_from_yaml = TestContract.from_yaml_str(as_yaml)
    assert rehydrated_from_yaml == contract


def test_contract_rejects_empty_subgoals_nonsequential_ids_and_missing_required_postconditions():
    with pytest.raises(ValueError, match="at least one SubGoal"):
        TestContract(
            contract_id="CT-EMPTY",
            title="Empty",
            start_url="http://127.0.0.1/",
            raw_goal="Empty goal",
            subgoals=[],
        ).validate_contract()

    bad_order = _build_valid_sample_contract()
    bad_order.subgoals[1].order = 9
    with pytest.raises(ValueError, match="non-sequential order"):
        bad_order.validate_contract()

    bad_sg_id = _build_valid_sample_contract()
    bad_sg_id.subgoals[1].id = "SG-5"
    with pytest.raises(ValueError, match="Non-sequential SubGoal id"):
        bad_sg_id.validate_contract()

    dup_pc = _build_valid_sample_contract()
    dup_pc.subgoals[2].postconditions[0].id = "PC-1"
    with pytest.raises(ValueError, match="Duplicate Postcondition id"):
        dup_pc.validate_contract()

    no_req_pc = _build_valid_sample_contract()
    for sg in no_req_pc.subgoals:
        for pc in sg.postconditions:
            pc.required = False
    with pytest.raises(ValueError, match="at least one required Postcondition"):
        no_req_pc.validate_contract()


def test_contract_rejects_plaintext_secrets_and_enforces_immutable_postconditions():
    leaked = _build_valid_sample_contract()
    leaked.subgoals[0].inputs["password"] = "PlaintextSecret123!"
    with pytest.raises(ValueError, match="Plaintext or unwrapped secret rejected"):
        leaked.validate_contract()

    baseline = _build_valid_sample_contract().validate_contract()

    # Allowed runtime progression: status + verified_evidence updates preserve immutability.
    progressed = TestContract.from_dict(baseline.to_yaml_dict())
    progressed.subgoals[0].status = "passed"
    progressed.subgoals[0].postconditions[0].verified_evidence = {"url": "http://127.0.0.1:8080/workspace"}
    baseline.enforce_immutable_postconditions(progressed)

    # Disallowed: dropping an immutable postcondition.
    dropped = TestContract.from_dict(baseline.to_yaml_dict())
    dropped.subgoals[1].postconditions.pop(0)
    with pytest.raises(ValueError, match="Immutable Postcondition 'PC-2' was dropped"):
        baseline.enforce_immutable_postconditions(dropped)

    # Disallowed: weakening required=True -> False or altering description.
    weakened = TestContract.from_dict(baseline.to_yaml_dict())
    weakened.subgoals[0].postconditions[0].required = False
    with pytest.raises(ValueError, match="cannot be weakened to optional"):
        baseline.enforce_immutable_postconditions(weakened)

    mutated_desc = TestContract.from_dict(baseline.to_yaml_dict())
    mutated_desc.subgoals[2].postconditions[0].description = "Any element visible"
    with pytest.raises(ValueError, match="definition .* was altered"):
        baseline.enforce_immutable_postconditions(mutated_desc)


# ======================================================================
# 2. Real Chromium: Hit-Testing, Occlusion & Screen Zones
# ======================================================================


@pytest.mark.asyncio
async def test_xray_hit_testing_excludes_hidden_and_backdrop_occluded_elements():
    html = """
    <!DOCTYPE html>
    <html>
    <head>
      <title>Zone & Occlusion Fixture</title>
      <style>
        body { margin: 0; font-family: sans-serif; }
        header {
          position: fixed; top: 0; left: 0; right: 0; height: 56px;
          z-index: 300; background: #111; color: #fff;
          display: flex; align-items: center; gap: 16px; padding: 0 20px;
        }
        header a { color: #fff; padding: 6px 10px; }
        main { margin-top: 72px; padding: 24px; }
        .closed-dropdown { display: none; }
        .open-menu-behind-modal {
          position: absolute; top: 130px; left: 24px;
          background: #eee; padding: 12px; z-index: 10;
        }
        .modal-backdrop {
          position: fixed; top: 56px; left: 0; right: 0; bottom: 0;
          background: rgba(0, 0, 0, 0.65); z-index: 100;
        }
        .modal-surface {
          position: fixed; top: 160px; left: 380px; width: 420px;
          background: #fff; padding: 24px; z-index: 200; border: 1px solid #333;
        }
      </style>
    </head>
    <body>
      <header>
        <nav>
          <a href="#overview">Overview</a>
          <a href="#settings">Settings</a>
        </nav>
      </header>

      <main>
        <button id="bg-primary">Background Save</button>
        <div class="closed-dropdown">
          <button role="menuitem">Hidden Menu Action</button>
        </div>
        <div class="open-menu-behind-modal">
          <button role="menuitem">Covered Dropdown Action</button>
        </div>
      </main>

      <div class="modal-backdrop"></div>
      <div class="modal-surface" role="dialog" aria-modal="true" aria-label="Confirm Operation">
        <h2>Confirm Operation</h2>
        <button id="modal-confirm">Confirm</button>
        <button id="modal-cancel">Cancel</button>
      </div>
    </body>
    </html>
    """
    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)

        visible_names = {el.name for el in snap.elements}
        assert "Hidden Menu Action" not in visible_names
        assert "Covered Dropdown Action" not in visible_names
        assert "Background Save" not in visible_names

        assert snap.excluded_hidden_count >= 1
        assert snap.excluded_occluded_count >= 2

        by_name = {el.name: el for el in snap.elements}
        assert by_name["Overview"].zone == "header"
        assert by_name["Settings"].zone == "header"
        assert by_name["Confirm Operation"].zone == "modal"
        assert by_name["Confirm"].zone == "modal"
        assert by_name["Cancel"].zone == "modal"
        for el in snap.elements:
            assert len(el.bbox) == 4
            assert el.bbox[2] >= 2 and el.bbox[3] >= 2


# ======================================================================
# 3. Real Chromium: Icon-Only Buttons, Interactive States & Password Masking
# ======================================================================


@pytest.mark.asyncio
async def test_xray_icon_only_labels_interactive_states_and_password_redaction():
    html = """
    <!DOCTYPE html>
    <html>
    <head><title>Controls Fixture</title></head>
    <body style="padding: 24px;">
      <main>
        <button id="svg-btn" style="width:36px;height:36px;">
          <svg width="20" height="20" viewBox="0 0 20 20">
            <title>Create repository</title>
            <rect width="18" height="18" x="1" y="1"></rect>
          </svg>
        </button>
        <button id="trash-btn" class="btn flex lucide-trash" style="width:36px;height:36px;"></button>
        <button id="menu-btn" aria-haspopup="menu" aria-expanded="false" style="width:36px;height:36px;">+</button>
        <label for="secret-field">Account Password</label>
        <input id="secret-field" type="password" value="Secret123!" required />
      </main>
    </body>
    </html>
    """
    async with _chromium_page() as page:
        await page.set_content(html)
        snap = await capture_xray_snapshot(page)

        by_name = {el.name: el for el in snap.elements}
        assert "Create repository" in by_name
        assert by_name["Create repository"].role == "button"

        assert "trash" in by_name
        assert by_name["trash"].role == "button"

        plus_btn = by_name["+"]
        assert plus_btn.states.get("haspopup") == "menu"
        assert plus_btn.states.get("expanded") is False

        pwd_input = by_name["Account Password"]
        assert pwd_input.role == "textbox"
        assert pwd_input.states.get("current_value") == "[REDACTED]"
        assert pwd_input.states.get("required") is True
        assert pwd_input.states.get("editable") is True
        assert "Secret123!" not in format_for_llm(snap)


# ======================================================================
# 4. Real Chromium: Network + Console Telemetry & wait_for_settle
# ======================================================================


class _TelemetryFixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/":
            body = b"""
            <!DOCTYPE html>
            <html>
            <head>
              <title>Telemetry App</title>
              <link rel="stylesheet" href="/static/theme.css" />
            </head>
            <body>
              <img src="/static/icon.png" alt="Logo" width="24" height="24" />
              <main>
                <button id="btn-create" onclick="createItem()">Create Item</button>
                <button id="btn-fail" onclick="trigger500()">Trigger 500</button>
                <button id="btn-js-err" onclick="triggerErrors()">Trigger JS Errors</button>
                <div id="result" role="status">Idle</div>
              </main>
              <script>
                async function createItem() {
                  const res = await fetch('/api/items', { method: 'POST', body: JSON.stringify({ ok: 1 }) });
                  if (res.status === 201) {
                    document.getElementById('result').textContent = 'Created';
                  }
                }
                async function trigger500() {
                  await fetch('/api/fail', { method: 'POST' });
                }
                function triggerErrors() {
                  console.error('Boom');
                  setTimeout(() => { nonExistentRuntimeSymbol(); }, 0);
                }
              </script>
            </body>
            </html>
            """
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.endswith(".css"):
            body = b"body { font-family: sans-serif; }"
            self.send_response(200)
            self.send_header("Content-Type", "text/css")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.endswith(".png"):
            # 1x1 transparent PNG
            png = (
                b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
                b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length:
            _ = self.rfile.read(length)
        if self.path == "/api/items":
            time.sleep(0.32)
            body = b'{"id": 101}'
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/fail":
            body = b'{"error": "internal_failure"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


@pytest.mark.asyncio
async def test_page_telemetry_tracker_settle_status_codes_errors_and_static_filtering():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TelemetryFixtureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        async with _chromium_page() as page:
            tracker = PageTelemetryTracker(page)
            await page.goto(f"http://127.0.0.1:{port}/")
            await tracker.wait_for_settle(page, quiet_ms=150, timeout_ms=3000)

            initial_step = tracker.drain_step_telemetry()
            initial_paths = [r.path for r in initial_step.responses]
            assert "/" in initial_paths
            assert not any(p.endswith((".css", ".png")) for p in initial_paths)

            # (a) Delayed 300ms POST /api/items -> wait_for_settle must wait until 201 finishes & DOM updates
            t0 = time.monotonic()
            await page.click("#btn-create")
            settled = await tracker.wait_for_settle(page, quiet_ms=150, timeout_ms=4000)
            elapsed_ms = (time.monotonic() - t0) * 1000
            assert settled is True
            assert elapsed_ms >= 300
            assert await page.text_content("#result") == "Created"

            create_step = tracker.drain_step_telemetry()
            assert len(create_step.responses) == 1
            assert create_step.responses[0].method == "POST"
            assert create_step.responses[0].path == "/api/items"
            assert create_step.responses[0].status == 201
            assert create_step.responses[0].ok is True
            assert create_step.responses[0].duration_ms >= 250

            # (b) Failing POST /api/fail (500) + (c) console.error("Boom") & uncaught exception
            await page.click("#btn-fail")
            await page.click("#btn-js-err")
            await tracker.wait_for_settle(page, quiet_ms=150, timeout_ms=3000)

            err_step = tracker.drain_step_telemetry()
            assert any(r.path == "/api/fail" and r.status == 500 and not r.ok for r in err_step.responses)
            assert any("Boom" in c for c in err_step.console_errors)
            assert any("nonExistentRuntimeSymbol" in p for p in err_step.page_errors)

            # Subsequent drain without activity must be completely empty
            empty_step = tracker.drain_step_telemetry()
            assert not empty_step.responses
            assert not empty_step.console_errors
            assert not empty_step.page_errors
            tracker.detach()
    finally:
        server.shutdown()
        server.server_close()


# ======================================================================
# 5. Real Chromium: DOM Mutation Diff & format_for_llm Rendering
# ======================================================================


@pytest.mark.asyncio
async def test_compute_xray_diff_detects_added_removed_changed_and_noop_buttons():
    html = """
    <!DOCTYPE html>
    <html>
    <head><title>Issue Detail</title></head>
    <body style="padding: 24px;">
      <header>
        <a href="#projects">Projects</a>
      </header>
      <main>
        <h1>Tax calculation mismatch</h1>
        <button onclick="noopAction()">Dead Action</button>
        <button id="state-btn">Close issue</button>
        <div id="toast-slot"></div>
      </main>
      <dialog id="confirm-dlg" open style="top: 180px;">
        <h2>Confirm Status Change</h2>
        <button onclick="applyClose()">Confirm Close</button>
      </dialog>
      <script>
        function noopAction() {
          // Intentional dead handler with zero DOM or network side effects
        }
        function applyClose() {
          document.getElementById('confirm-dlg').removeAttribute('open');
          document.getElementById('state-btn').textContent = 'Reopen issue';
          const alertEl = document.createElement('div');
          alertEl.setAttribute('role', 'alert');
          alertEl.textContent = 'Issue closed';
          document.getElementById('toast-slot').appendChild(alertEl);
        }
      </script>
    </body>
    </html>
    """
    async with _chromium_page() as page:
        await page.set_content(html)

        # 1. Clicking dead no-op button -> has_meaningful_delta == False
        snap_0 = await capture_xray_snapshot(page)
        await page.get_by_role("button", name="Dead Action").click()
        snap_noop = await capture_xray_snapshot(page)
        noop_diff = compute_xray_diff(snap_0, snap_noop)

        assert noop_diff.has_meaningful_delta is False
        assert noop_diff.added == []
        assert noop_diff.removed == []
        assert noop_diff.changed == []

        # 2. Clicking "Confirm Close" closes dialog, mutates "Close issue" -> "Reopen issue", inserts role="alert"
        await page.get_by_role("button", name="Confirm Close").click()
        snap_after = await capture_xray_snapshot(page)
        diff = compute_xray_diff(snap_noop, snap_after)

        assert diff.has_meaningful_delta is True
        added_names = {(el.role, el.name) for el in diff.added}
        removed_names = {(el.role, el.name) for el in diff.removed}

        assert ("alert", "Issue closed") in added_names
        assert ("button", "Confirm Close") in removed_names
        assert ("heading", "Confirm Status Change") in removed_names

        assert len(diff.changed) == 1
        mut = diff.changed[0]
        assert mut.role == "button"
        assert mut.before_name == "Close issue"
        assert mut.after_name == "Reopen issue"
        assert mut.changes["name"] == ("Close issue", "Reopen issue")

        rendered = format_for_llm(snap_after, diff)
        assert "[PAGE]" in rendered
        assert "[DIFF] meaningful_delta=true" in rendered
        assert '"Reopen issue"' in rendered
        assert '"Issue closed"' in rendered
        assert "[ZONES]" in rendered
