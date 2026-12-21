"""Unit tests for Stage 1.5 Explore Foundation Hardening (5 universal plumbing invariants)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents import mcp_bridge
from agents.explorer_v2.dom_probes import (
    DOM_PROBE_JS,
    QUERY_ALL_DEEP_JS,
    build_aria_select_js,
    build_clear_and_set_input_js,
    build_occluded_click_fallback_js,
    build_occlusion_and_overlay_diagnostic_js,
)
from agents.explorer_v2.ledger import (
    ExplorerV2Decision,
    MilestoneTracker,
    ProgressLedger,
    compute_state_fingerprint,
    verify_finish_evidence,
)
from agents.explorer_v2.perception import (
    LosslessPerception,
    MissingSecretEnvError,
    build_focused_snapshot_excerpt,
    resolve_action_secrets,
    scrub_secret_values,
)
from agents.explorer_v2.stage1_hygiene import compact_ax_lines
from utils import workflow_decisions


# ---------------------------------------------------------------------------
# Invariant 1: Single pre-dispatch secret resolution + scrubbing
# ---------------------------------------------------------------------------


def test_resolve_action_secrets_resolves_and_scrubs_nested_payloads():
    env = {"DEMO_USER": "alice@example.test", "DEMO_PASS": "s3cr3t-Pass!"}
    payload = {
        "fields": [
            {"name": "Username", "value": "${ENV:DEMO_USER}"},
            {"name": "Password", "value": "${ENV:DEMO_PASS}"},
        ],
        "note": "Login for ${ENV:DEMO_USER}",
    }
    resolved, scrub_map = resolve_action_secrets(payload, env=env)
    assert resolved["fields"][0]["value"] == "alice@example.test"
    assert resolved["fields"][1]["value"] == "s3cr3t-Pass!"
    assert resolved["note"] == "Login for alice@example.test"

    scrubbed = scrub_secret_values(
        {"log": "Typed s3cr3t-Pass! for alice@example.test", "raw": ["s3cr3t-Pass!"]},
        scrub_map,
    )
    assert "s3cr3t-Pass!" not in scrubbed["log"]
    assert "alice@example.test" not in scrubbed["log"]
    assert "${ENV:DEMO_PASS}" in scrubbed["log"]
    assert "${ENV:DEMO_USER}" in scrubbed["log"]
    assert scrubbed["raw"] == ["${ENV:DEMO_PASS}"]


def test_resolve_action_secrets_fails_closed_on_missing_env():
    with pytest.raises(MissingSecretEnvError, match="INFRA_ERROR: MISSING_ENV_VAR"):
        resolve_action_secrets("${ENV:UNSET_SECRET_XYZ}", env={})


@pytest.mark.asyncio
async def test_fill_form_and_type_resolve_env_secrets_before_mcp_dispatch(monkeypatch):
    monkeypatch.setenv("TEST_PASSWORD", "ResolvedSecret#99")
    monkeypatch.setenv("TEST_USERNAME", "resolved_user")
    monkeypatch.delenv("MISSING_TOKEN_ABC", raising=False)

    mcp = SimpleNamespace(call_tool=AsyncMock(return_value="- Page URL: https://app.test/login\n"))
    perception = LosslessPerception(mcp, "https://app.test/login")
    before_state = SimpleNamespace(
        url="https://app.test/login",
        snapshot="- Page URL: https://app.test/login\n",
        controls=[],
        rendered_text="",
        input_values={},
        validation_messages={},
        loading_active=False,
        network_busy=False,
        pending_requests=0,
        page_info={},
        select_options={},
        dialog_events=[],
        transient_events=[],
        control_states=[],
        portal_containers=[],
    )

    entries = [
        {
            "target": {"ref": "e1", "role": "textbox", "name": "Username", "captured_locator_verified": True},
            "literal_value": "${ENV:TEST_USERNAME}",
        },
        {
            "target": {"ref": "e2", "role": "textbox", "name": "Password", "captured_locator_verified": True},
            "literal_value": "${ENV:TEST_PASSWORD}",
        },
    ]
    await perception.execute_fill_form(entries, "https://app.test/login", before_state=before_state)

    fill_calls = [c for c in mcp.call_tool.await_args_list if c.args[0] == "browser_fill_form"]
    assert len(fill_calls) == 1
    dispatched_fields = fill_calls[0].args[1]["fields"]
    assert dispatched_fields[0]["value"] == "resolved_user"
    assert dispatched_fields[1]["value"] == "ResolvedSecret#99"

    # Missing env var must fail closed before calling MCP
    with pytest.raises(MissingSecretEnvError, match="INFRA_ERROR: MISSING_ENV_VAR"):
        await perception.execute_action(
            "type",
            {"ref": "e2", "role": "textbox", "name": "Token", "captured_locator_verified": True},
            "https://app.test/login",
            text="${ENV:MISSING_TOKEN_ABC}",
            before_state=before_state,
        )


# ---------------------------------------------------------------------------
# Invariant 2: Upstream live snapshot compaction + low-latency turn routing
# ---------------------------------------------------------------------------


def test_upstream_live_snapshot_compaction_shrinks_dense_ax_tree_preserving_dialogs():
    rows = [
        f'    - row "Item Row {i} with long metadata description {"x" * 180}" [ref=r{i}]:\n'
        f'      - cell "Row {i}"\n'
        f'      - button "Open {i}" [ref=b{i}]'
        for i in range(180)
    ]
    dense_snapshot = (
        "### Page\n"
        "- Page URL: https://spa.example.test/items\n"
        "- Page Title: Dense Workspace\n"
        "```yaml\n"
        "- main:\n"
        '  - dialog "Confirm Action" [ref=d1]:\n'
        '    - button "Confirm" [ref=d2]\n'
        "  - table:\n"
        + "\n".join(rows)
        + "\n```\n"
    )
    assert len(dense_snapshot) > 50_000

    compacted = compact_ax_lines(dense_snapshot, keep_text=True, max_siblings_per_container=8, max_chars=12_000)
    assert len(compacted) <= 12_000
    assert 'dialog "Confirm Action"' in compacted
    assert 'button "Confirm"' in compacted
    assert "more sibling items compacted" in compacted

    excerpt = build_focused_snapshot_excerpt(compacted, "Confirm action in dialog", max_chars=4500)
    assert len(excerpt) <= 4500
    assert 'dialog "Confirm Action"' in excerpt


def test_workflow_decision_model_prefers_low_latency_default(monkeypatch):
    monkeypatch.delenv("QA_WORKFLOW_MODEL", raising=False)
    monkeypatch.delenv("QA_EXPLORE_MODEL", raising=False)
    monkeypatch.delenv("QA_LLM_MODEL", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    assert workflow_decisions.resolve_workflow_decision_model() == workflow_decisions.DEFAULT_FAST_EXPLORE_MODEL

    monkeypatch.setenv("QA_WORKFLOW_MODEL", "custom/fast-model")
    assert workflow_decisions.resolve_workflow_decision_model() == "custom/fast-model"


# ---------------------------------------------------------------------------
# Invariant 3: Bounded navigation + force-kill subprocess teardown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bounded_navigate_interactive_fallback_and_https_flag(monkeypatch):
    monkeypatch.delenv("QA_IGNORE_HTTPS_ERRORS", raising=False)
    bridge_default = mcp_bridge.PlaywrightMCPBridge(use_auth=False, headless=True)
    assert bridge_default.ignore_https_errors is False

    bridge_insecure = mcp_bridge.PlaywrightMCPBridge(use_auth=False, headless=True, ignore_https_errors=True)
    assert bridge_insecure.ignore_https_errors is True

    class HangingNavSession:
        async def call_tool(self, tool_name: str, arguments: dict):
            if tool_name == "browser_navigate":
                await asyncio.sleep(5.0)
            if tool_name == "browser_evaluate":
                return SimpleNamespace(
                    isError=False,
                    content=[SimpleNamespace(text='{"readyState":"interactive","url":"https://ad-heavy.test/","hasContent":true}')],
                )
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text="ok")])

    monkeypatch.setattr(mcp_bridge, "NAVIGATE_MCP_TOOL_TIMEOUT_S", 0.2)
    bridge_default._connected = True
    bridge_default.session = HangingNavSession()

    t0 = time.monotonic()
    res = await bridge_default.call_tool("browser_navigate", {"url": "https://ad-heavy.test/"})
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    assert "interactive fallback" in res


@pytest.mark.asyncio
async def test_disconnect_force_kills_hung_subprocess_tree_within_budget(monkeypatch):
    # Spawn a real hung Python child process and verify disconnect() force-kills it within <= 6s
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        class HungExitStack:
            async def aclose(self):
                await asyncio.sleep(30.0)

        monkeypatch.setattr(mcp_bridge, "TEARDOWN_GRACE_TIMEOUT_S", 0.3)
        bridge = mcp_bridge.PlaywrightMCPBridge(use_auth=False, headless=True)
        bridge._connected = True
        bridge._exit_stack = HungExitStack()
        bridge._server_pid = proc.pid

        t0 = time.monotonic()
        await bridge.disconnect()
        elapsed = time.monotonic() - t0
        assert elapsed <= 6.0
        assert proc.wait(timeout=3.0) is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


# ---------------------------------------------------------------------------
# Invariant 4: Recursive Shadow DOM probes + portal-aware stall recovery
# ---------------------------------------------------------------------------


def test_shadow_dom_query_all_deep_and_portal_fingerprint_delta():
    assert "queryAllDeep" in QUERY_ALL_DEEP_JS
    assert "shadowRoot" in QUERY_ALL_DEEP_JS
    assert "queryAllDeep(document" in DOM_PROBE_JS
    assert "queryAllDeep(document" in build_occluded_click_fallback_js("button", "Save")
    assert "queryAllDeep(document" in build_clear_and_set_input_js("Email", "a@b.c")
    assert "queryAllDeep(document" in build_aria_select_js("Role", "Editor")

    diag_js = build_occlusion_and_overlay_diagnostic_js("button", "Apply")
    assert "elementFromPoint" in diag_js
    assert "open_overlays" in diag_js

    snap = "- Page URL: https://app.test/issues\n- button 'Filter'\n"
    fp_unchecked = compute_state_fingerprint(
        "https://app.test/issues",
        snap,
        [],
        control_states=[{"role": "menuitemcheckbox", "accessible_name": "Bug", "aria_checked": "false", "portal_role": "menu"}],
        portal_containers=[{"role": "menu", "name": "Labels", "item_count": 2, "sample_items": ["Bug", "Docs"]}],
    )
    fp_checked = compute_state_fingerprint(
        "https://app.test/issues",
        snap,
        [],
        control_states=[{"role": "menuitemcheckbox", "accessible_name": "Bug", "aria_checked": "true", "portal_role": "menu"}],
        portal_containers=[{"role": "menu", "name": "Labels", "item_count": 2, "sample_items": ["Bug", "Docs"]}],
    )
    assert fp_unchecked.digest != fp_checked.digest
    assert fp_unchecked.portal_state_hash != fp_checked.portal_state_hash

    # Default ProgressLedger max_stalls is now 3
    ledger = ProgressLedger()
    assert ledger.max_stalls == 3


# ---------------------------------------------------------------------------
# Invariant 5: Evidence-grounded finish gate
# ---------------------------------------------------------------------------


def test_evidence_grounded_finish_gate_rejects_hallucinated_create_from_filter_only():
    workflow = "Create a new record, filter for it in the table, update its status, and verify the updated row."
    tracker = MilestoneTracker.from_workflow(workflow)
    before_fp = compute_state_fingerprint("https://app.test/", "- textbox 'Filter vendor'", [])
    after_fp = compute_state_fingerprint(
        "https://app.test/",
        "- textbox 'Filter vendor'",
        [],
        input_values={"Filter vendor": "status"},
    )
    # Typing into a filter box MUST NOT satisfy M1 ("Create a new record") or M3 ("update its status")
    satisfied = tracker.evaluate_post_action(
        action="type",
        target={"role": "textbox", "name": "Filter vendor"},
        before_url="https://app.test/",
        after_url="https://app.test/",
        before_snapshot="- textbox 'Filter vendor'",
        after_snapshot="- textbox 'Filter vendor'",
        before_controls=[],
        after_controls=[],
        before_fp=before_fp,
        after_fp=after_fp,
        input_text="status",
        before_input_values={"Filter vendor": ""},
        after_input_values={"Filter vendor": "status"},
    )
    assert "M1" not in satisfied

    filter_only_actions = [
        {
            "action": {"action": "click"},
            "target": {"role": "textbox", "name": "Filter vendor"},
            "before_url": "https://app.test/",
            "after_url": "https://app.test/",
        },
        {
            "action": {"action": "type", "text": "status"},
            "target": {"role": "textbox", "name": "Filter vendor"},
            "before_url": "https://app.test/",
            "after_url": "https://app.test/",
        },
    ]
    unmet = verify_finish_evidence(workflow, filter_only_actions, tracker.milestones)
    assert unmet, "Expected finish evidence gate to reject filter-only trace for create+update workflow"

    # When a real button click + status select occur, finish evidence passes
    real_actions = filter_only_actions + [
        {
            "action": {"action": "click"},
            "target": {"role": "button", "name": "Create Record"},
            "before_url": "https://app.test/",
            "after_url": "https://app.test/",
        },
        {
            "action": {"action": "select", "option_value": "Approved"},
            "target": {"role": "combobox", "name": "Status"},
            "before_url": "https://app.test/",
            "after_url": "https://app.test/",
        },
    ]
    assert verify_finish_evidence(workflow, real_actions, tracker.milestones) == []
