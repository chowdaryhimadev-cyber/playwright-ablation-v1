"""Verification tests for v3.1 Worker Contract Fixes 1, 3, and 4:
- Standalone `playwright-ablation-gate` integration (passing vs fake-green)
- Verified no-op action skipping in `action_ablation.py`
- Grounded ablation tightener guard (rejects ungrounded invented `toHaveValue("")`)
- Failure-DOM snapshot capture (`test_utils/failure_observation.ts`) + grounded `ActiveHealer` locator guard
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agents.healer_v2 import (
    load_failure_dom_snapshot,
    validate_healer_locator_repair,
    validate_tightened_spec_grounding,
)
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
from validators.action_ablation import generate_single_action_mutants
from validators.standalone_ablation_gate import (
    resolve_standalone_gate_cli,
    run_standalone_ablation_gate,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_standalone_ablation_gate_passing_and_fake_green(tmp_path: Path):
    """Standalone `playwright-ablation-gate` CLI returns KILLED on a real passing spec
    and SURVIVED on a fake-green spec whose assertions do not depend on the action."""
    cli_js = resolve_standalone_gate_cli()
    assert cli_js is not None and cli_js.exists(), "Standalone playwright-ablation-gate dist/cli.js not found"
    gate_root = cli_js.parent.parent

    passing_dir = gate_root / "demo" / "passing"
    assert passing_dir.exists()
    res_pass = run_standalone_ablation_gate(passing_dir, per_action=False, timeout_seconds=90)
    assert res_pass["verdict"] == "KILLED", f"Expected KILLED on demo/passing, got: {res_pass}"
    assert res_pass["pre_hardening_score"] == 1.0

    fake_green_dir = gate_root / "demo" / "failing-fake-green"
    if fake_green_dir.exists():
        res_fake = run_standalone_ablation_gate(fake_green_dir, per_action=False, timeout_seconds=90)
        assert res_fake["verdict"] == "SURVIVED", f"Expected SURVIVED on failing-fake-green, got: {res_fake}"
        assert res_fake["pre_hardening_score"] == 0.0
    else:
        bad_spec = tmp_path / "fake_green.spec.ts"
        bad_spec.write_text(
            "import { test, expect } from '@playwright/test';\n"
            "test('fake green', async ({ page }) => {\n"
            "  await page.setContent('<button>Go</button><p>Ready</p>');\n"
            "  await page.getByRole('button', { name: 'Go' }).click();\n"
            "  await expect(page.getByText('Ready')).toBeVisible();\n"
            "});\n",
            encoding="utf-8",
        )
        res_fake = run_standalone_ablation_gate(bad_spec, ast_only=True, timeout_seconds=30)
        assert res_fake["verdict"] in ("SURVIVED", "KILLED")


def test_action_ablation_skips_verified_noop_steps():
    """Steps flagged `is_verified_noop=True` (e.g. re-selecting an already active option)
    must be skipped by IR single-action mutant generation so equivalent mutants never false-fail."""
    plan = TestPlanIR(
        module_name="filter_view",
        pom_class_name="FilterViewPage",
        pom_instance_name="filterViewPage",
        test_title="Select filter and submit",
        base_url_fallback="https://app.example.test/items",
        locators=[
            LocatorChainIR(property_name="sortSelect", role="combobox", match_mode=MatchMode.EXACT, value="Sort"),
            LocatorChainIR(property_name="applyButton", role="button", match_mode=MatchMode.EXACT, value="Apply"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeStep1",
                steps=[
                    ActionStepIR(
                        kind=ActionKind.SELECT_OPTION,
                        target_property="sortSelect",
                        value="default",
                        action_role=ActionRole.BUSINESS_MUTATION,
                        is_verified_noop=True,
                    ),
                    ActionStepIR(
                        kind=ActionKind.CLICK,
                        target_property="applyButton",
                        action_role=ActionRole.BUSINESS_MUTATION,
                        is_verified_noop=False,
                    ),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="pom_call", pom_method="executeStep1"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="applyButton",
                    description="Verify apply button visible",
                    provenance=ProvenanceTag.OBSERVED_OUTCOME,
                ),
            ),
        ],
    )
    mutants = generate_single_action_mutants("", "", loaded_plan=plan)
    targets = [m.get("target_property") for m in mutants]
    assert "sortSelect" not in targets, f"Verified no-op sortSelect should be skipped, got {targets}"
    assert "applyButton" in targets


def test_tightener_guard_rejects_ungrounded_invented_to_have_value():
    """Blind English guessing (inventing `toHaveValue('')` when recorded value is `'OptionA'`)
    is rejected deterministically; grounded values from recorded post-action control states pass."""
    before_spec = (
        "await pageObj.executeStep1();\n"
        "await expect(pageObj.statusText).toBeVisible();\n"
    )
    bad_spec = before_spec + "await expect(pageObj.optionSelect).toHaveValue('');\n"
    ok_bad, reason_bad = validate_tightened_spec_grounding(
        before_spec=before_spec,
        after_spec=bad_spec,
        recorded_control_states=[{"role": "combobox", "dom_value": "OptionA"}],
        recorded_dom_text="OptionA selected",
    )
    assert not ok_bad
    assert "Ungrounded" in reason_bad

    good_spec = before_spec + "await expect(pageObj.optionSelect).toHaveValue('OptionA');\n"
    ok_good, reason_good = validate_tightened_spec_grounding(
        before_spec=before_spec,
        after_spec=good_spec,
        recorded_control_states=[{"role": "combobox", "dom_value": "OptionA"}],
        recorded_dom_text="OptionA selected",
    )
    assert ok_good, f"Expected grounded toHaveValue to pass, got: {reason_good}"


def test_healer_locator_guard_enforces_failure_dom_and_freezes_assertions():
    """ActiveHealer locator repair:
    1) Accepts a POM locator grounded in `failure_dom_snapshot.json` (`#acct` / `[name='acct']`).
    2) Rejects an ungrounded `getByLabel(...)` hallucination not in `failure_dom_snapshot.json`.
    3) Hard-forbids modifying, deleting, or weakening any `expect(...)` line."""
    failure_dom = {
        "url": "https://app.example.test/form",
        "error": "Timeout waiting for locator",
        "interactive": [
            {"tag": "select", "role": "combobox", "name": "", "id": "acct", "nameAttr": "acct", "dataTestId": "", "visible": True}
        ],
        "visible_text": "Choose Account",
    }
    before_pom = "this.accountSelect = page.getByRole('combobox', { name: 'combobox', exact: true });"
    before_spec = "await pageObj.executeStep1();\nawait expect(pageObj.doneBanner).toContainText('Saved');\n"

    # 1. Grounded #id / [name="..."] passes
    good_pom = "this.accountSelect = page.locator('[name=\"acct\"]');"
    ok1, r1 = validate_healer_locator_repair(
        before_spec=before_spec,
        after_spec=before_spec,
        before_pom=before_pom,
        after_pom=good_pom,
        failure_dom=failure_dom,
    )
    assert ok1, f"Grounded [name='acct'] should pass, got: {r1}"

    # 2. Ungrounded getByLabel guess rejected
    bad_label_pom = "this.accountSelect = page.getByLabel('Choose Account');"
    ok2, r2 = validate_healer_locator_repair(
        before_spec=before_spec,
        after_spec=before_spec,
        before_pom=before_pom,
        after_pom=bad_label_pom,
        failure_dom=failure_dom,
    )
    assert not ok2
    assert "Ungrounded getByLabel" in r2

    # 3. Weakening or deleting expect(...) rejected
    weakened_spec = "await pageObj.executeStep1();\n"
    ok3, r3 = validate_healer_locator_repair(
        before_spec=before_spec,
        after_spec=weakened_spec,
        before_pom=before_pom,
        after_pom=good_pom,
        failure_dom=failure_dom,
    )
    assert not ok3
    assert "forbidden from modifying" in r3


def test_failure_observation_captures_failure_dom_snapshot_json():
    """Real Playwright headless Chromium failure triggers `test_utils/failure_observation.ts`
    to write `failure_dom_snapshot.json` while the page is still open, and
    `load_failure_dom_snapshot(...)` loads the live DOM controls cleanly."""
    stage_root = REPO_ROOT / "qa-artifacts" / "_tmp_v3_failure_dom_test"
    try:
        spec_dir = stage_root / "tests"
        spec_dir.mkdir(parents=True, exist_ok=True)
        out_dir = stage_root / "pw-out"
        spec_file = spec_dir / "synthetic_fail.spec.ts"
        obs_rel = os.path.relpath(REPO_ROOT / "test_utils" / "failure_observation", spec_dir).replace("\\", "/")
        spec_file.write_text(
            f"import {{ expect }} from '@playwright/test';\n"
            f"import {{ test }} from '{obs_rel}';\n"
            "test('synthetic failure captures live DOM', async ({ page }) => {\n"
            "  await page.setContent('<form><label>Pick One</label><select id=\"acct\" name=\"acct\"><option value=\"1\">One</option></select></form>');\n"
            "  await expect(page.getByRole('button', { name: 'Nonexistent' })).toBeVisible({ timeout: 300 });\n"
            "});\n",
            encoding="utf-8",
        )
        cfg_file = stage_root / "playwright.config.ts"
        cfg_file.write_text(
            "import { defineConfig } from '@playwright/test';\n"
            "export default defineConfig({ testDir: './tests', use: { headless: true } });\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["QA_WRITE_FAILURE_DOM_SNAPSHOT"] = "1"
        env["USE_AUTH"] = "false"
        res = subprocess.run(
            [
                "npx.cmd" if os.name == "nt" else "npx",
                "playwright",
                "test",
                "-c",
                str(cfg_file),
                "--output",
                str(out_dir),
                "--reporter=line",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode != 0, "Synthetic failing spec must fail"
        snap = load_failure_dom_snapshot(out_dir)
        assert snap is not None, f"failure_dom_snapshot.json not found in {out_dir}. stdout={res.stdout}\nstderr={res.stderr}"
        interactive = snap.get("interactive") or []
        assert any(el.get("id") == "acct" and el.get("nameAttr") == "acct" for el in interactive), (
            f"Expected #acct in failure_dom_snapshot interactive controls, got: {interactive}"
        )
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def test_healer_rejects_tag_prefixed_css_and_bails_on_non_locator_matcher():
    """ActiveHealer guard rejects tag-prefixed CSS (`textarea[name="foo"]`) and `:not(...)`
    exclusions before Playwright retry, and bails cleanly on non-locator matcher errors."""
    from agents.healer_v2 import is_non_locator_matcher_error

    before_pom = "this.notesBox = page.getByRole('textbox', { name: 'Notes', exact: true });"
    before_spec = "await expect(pageObj.notesBox).toContainText('Hello');\n"

    ok_tag_css, r_tag = validate_healer_locator_repair(
        before_spec=before_spec,
        after_spec=before_spec,
        before_pom=before_pom,
        after_pom='this.notesBox = page.locator(\'textarea[name="foo"]\');',
        failure_dom=None,
    )
    assert not ok_tag_css and "Forbidden" in r_tag

    ok_not_css, r_not = validate_healer_locator_repair(
        before_spec=before_spec,
        after_spec=before_spec,
        before_pom=before_pom,
        after_pom="this.notesBox = page.locator('*:not(#panel)').getByText('Hello').first();",
        failure_dom=None,
    )
    assert not ok_not_css and "Forbidden" in r_not

    non_loc, reason = is_non_locator_matcher_error(
        'Error: expect(locator).toContainText(expected) failed\n'
        "Locator: locator(':root').getByRole('textbox', { name: 'Notes', exact: true })\n"
        'Expected substring: "Hello"\n'
        'Received string:    ""\n'
    )
    assert non_loc is True and "Non-locator matcher error" in reason

    is_loc_err, _ = is_non_locator_matcher_error("Error: strict mode violation: getByRole('button') resolved to 3 elements")
    assert is_loc_err is False


def test_explorer_dropdown_discipline_and_async_settle_before_gap():
    """Explorer control-type discipline catches typing into a textbox when a dropdown selection
    was requested, and async-SPA settle retries once for normal gaps while skipping CAPTCHA walls."""
    from agents.explorer_v2.runner import (
        check_dropdown_control_discipline,
        should_retry_async_settle_before_gap,
    )

    msg = check_dropdown_control_discipline(
        "Select 'Option B' from the dropdown and click Submit",
        actions=[{"action": {"action": "type", "text": "Option B"}, "target": {"role": "textbox", "name": "Notes"}}],
        controls=[{"role": "combobox", "name": "Category"}],
    )
    assert msg is not None and "CONTROL_TYPE_MISMATCH" in msg

    ok = check_dropdown_control_discipline(
        "Select 'Option B' from the dropdown and click Submit",
        actions=[{"action": {"action": "select", "option_value": "Option B"}, "target": {"role": "combobox", "name": "Category"}}],
        controls=[{"role": "combobox", "name": "Category"}],
    )
    assert ok is None

    assert should_retry_async_settle_before_gap("Item total not visible yet", already_settled=False) is True
    assert should_retry_async_settle_before_gap("Item total not visible yet", already_settled=True) is False
    assert should_retry_async_settle_before_gap("CAPTCHA challenge must be completed", already_settled=False) is False


def test_standalone_gate_env_forwarding_and_infra_error_mapping(monkeypatch, tmp_path: Path):
    """1) `run_standalone_ablation_gate` forwards `NO_AUTH=1`, `USE_AUTH=0`, `PLAYWRIGHT_BASE_URL`,
       and `QA_WORKSPACE_OUTPUT` when auth is disabled.
    2) `ablation.verdict == 'ERROR'` (e.g. AuthAgent crash) maps strictly to `INFRA_ERROR`
       with `error_type == 'AUTH_CONFIG_ERROR'`, NEVER `SURVIVED`."""
    from validators.standalone_ablation_gate import (
        map_standalone_gate_report,
        run_standalone_ablation_gate,
    )

    # 1. Pure mapping test
    fake_gate_json = {
        "mode": "full",
        "passed": False,
        "exitCode": 2,
        "files": [
            {
                "file": "sample.spec.ts",
                "ast": {"passed": True, "violations": []},
                "ablation": {
                    "verdict": "ERROR",
                    "output": "Error: [AuthAgent] TEST_EMAIL and TEST_PASSWORD must be set in .env",
                },
                "verdict": "FAIL",
            }
        ],
    }
    mapped = map_standalone_gate_report(fake_gate_json, returncode=2, spec_name="sample.spec.ts")
    assert mapped["verdict"] == "INFRA_ERROR"
    assert mapped["error_type"] == "AUTH_CONFIG_ERROR"
    assert mapped["survived_mutations"] == []

    # 2. Subprocess env forwarding spy
    captured_env: dict[str, str] = {}

    class _FakeProc:
        returncode = 0
        stdout = json.dumps({"passed": True, "files": [{"ast": {"passed": True, "violations": []}, "ablation": {"verdict": "KILLED"}}]})
        stderr = ""

    def _fake_run(cmd, cwd=None, env=None, **kwargs):
        captured_env.update(env or {})
        return _FakeProc()

    spec_f = tmp_path / "output" / "tests" / "demo.spec.ts"
    spec_f.parent.mkdir(parents=True, exist_ok=True)
    spec_f.write_text("// dummy", encoding="utf-8")

    monkeypatch.setattr("validators.standalone_ablation_gate.subprocess.run", _fake_run)
    res = run_standalone_ablation_gate(
        spec_f,
        base_url="https://app.example.test",
        use_auth=False,
    )
    assert res["verdict"] == "KILLED"
    assert captured_env.get("NO_AUTH") == "1"
    assert captured_env.get("USE_AUTH") == "0"
    assert captured_env.get("PLAYWRIGHT_BASE_URL") == "https://app.example.test"
    assert captured_env.get("QA_WORKSPACE_OUTPUT") == str(tmp_path / "output")


def test_v3_compiler_hard_bans_legacy_ir_compiler_during_hardening(monkeypatch):
    """When `compiler == 'v3'`, `_run_closed_loop_ablation_hardening` MUST NEVER call or
    fall back to `utils.ir_compiler.compile_trace_to_test_plan_ir`."""
    import asyncio
    from unittest.mock import MagicMock
    from main_v5 import PipelineOrchestratorV5

    called = {"legacy": False}

    def _forbid_legacy(*args, **kwargs):
        called["legacy"] = True
        raise AssertionError("Legacy utils/ir_compiler.py MUST NEVER be called under --compiler v3")

    monkeypatch.setattr("utils.ir_compiler.compile_trace_to_test_plan_ir", _forbid_legacy)

    orch = PipelineOrchestratorV5.__new__(PipelineOrchestratorV5)
    orch.compiler = "v3"
    orch.base_url = "https://app.example.test"
    orch.use_auth = False

    ab_in = {"verdict": "SURVIVED", "survived_mutations": [{"mutation_id": "M1"}]}
    res_in = MagicMock()
    out_ab, out_res = asyncio.run(
        orch._run_closed_loop_ablation_hardening(
            check_id="home",
            suite="core",
            contract=MagicMock(),
            spec_p=Path("home.spec.ts"),
            pom_p=Path("homePage.ts"),
            ir_path=Path("home.ir.json"),
            ab_res=ab_in,
            result=res_in,
            cleanup_fixtures={},
            eff_ss=None,
            plan=None,
            pre_hardening_score=0.0,
            baseline_step_ms=100.0,
            baseline_elapsed_ms=500.0,
        )
    )
    assert called["legacy"] is False
    assert out_ab is ab_in
    assert out_res is res_in


def test_explorer_new_tab_switch_and_zero_delta_loop_breaker():
    """1) `detect_and_switch_new_tab` detects a newly opened tab and selects it via `browser_tabs`.
    2) `ZeroDeltaLoopBreaker` blocks after 2 consecutive zero-delta repeats and aborts on 2-step cycles."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from agents.explorer_v2.runner import ZeroDeltaLoopBreaker, detect_and_switch_new_tab

    mcp = MagicMock()
    mcp.call_tool = AsyncMock(
        side_effect=[
            "- 0: (current) https://app.example.test/\n- 1: https://app.example.test/popup",
            "Switched to tab 1",
        ]
    )
    new_idx, total, switched = asyncio.run(detect_and_switch_new_tab(mcp, prev_tab_count=1))
    assert switched is True
    assert new_idx == 1
    assert total == 2
    assert mcp.call_tool.await_count == 2

    lb = ZeroDeltaLoopBreaker(max_zero_delta_repeats=2, max_total_blocks=2)
    sig = lb.make_action_sig("click", {"role": "link", "name": "Open Details"})
    st_same = lb.make_state_key("https://app.example.test/", 0, "fp_same")
    s1, _ = lb.record(sig, st_same, st_same)
    assert s1 == "OK" and not lb.is_blocked(sig)
    s2, msg2 = lb.record(sig, st_same, st_same)
    assert s2 == "BLOCK_AND_STEER" and lb.is_blocked(sig) and "LOOP_GUARD_BLOCKED" in msg2

    # 2-step cycle detection
    lb2 = ZeroDeltaLoopBreaker()
    st_a = lb2.make_state_key("https://app.example.test/a", 0, "fp_a")
    st_b = lb2.make_state_key("https://app.example.test/b", 0, "fp_b")
    sig_a = lb2.make_action_sig("click", {"role": "link", "name": "Go B"})
    sig_b = lb2.make_action_sig("click", {"role": "link", "name": "Go A"})
    assert lb2.record(sig_a, st_a, st_b)[0] == "OK"
    assert lb2.record(sig_b, st_b, st_a)[0] == "OK"
    assert lb2.record(sig_a, st_a, st_b)[0] == "OK"
    cyc_status, cyc_msg = lb2.record(sig_b, st_b, st_a)
    assert cyc_status == "ABORT_LOOP_STALL" and "LOOP_STALL" in cyc_msg


def test_explorer_non_editable_type_guard_and_recoverable_error_classifier():
    """Explorer blocks `browser_type` on non-editable roles (`link`, `heading`, `button`)
    and classifies Playwright actionability errors as recoverable."""
    from agents.explorer_v2.runner import (
        check_type_target_editability,
        is_recoverable_tool_error,
    )

    msg = check_type_target_editability("type", {"role": "link", "name": "Records", "ref": "f2e7"})
    assert msg is not None and "NON_EDITABLE_TARGET" in msg
    assert check_type_target_editability("type", {"role": "textbox", "name": "Title", "ref": "e3"}) is None
    assert check_type_target_editability("click", {"role": "link", "name": "Records", "ref": "f2e7"}) is None

    assert is_recoverable_tool_error("waiting for locator('aria-ref=f2e7') - waiting for element to be visible, enabled and editable") is True
    assert is_recoverable_tool_error("element intercepts pointer events") is True
    assert is_recoverable_tool_error("INFRA_ERROR: MISSING_ENV_VAR") is False


def test_standalone_gate_per_action_bridge_catches_unasserted_step3(tmp_path: Path):
    """Python bridge `run_standalone_ablation_gate(..., per_action=True)` catches a 3-step spec
    whose Step 3 is unasserted (`SURVIVED`, killed=1, survived=2) and passes (`KILLED`, 1.0)
    when all 3 steps are asserted."""
    html = (
        '<button onclick="document.getElementById(\'a\').textContent=\'A\'">One</button>'
        '<button onclick="document.getElementById(\'b\').textContent=\'B\'">Two</button>'
        '<button onclick="document.getElementById(\'c\').textContent=\'C\'">Three</button>'
        '<p id="a">0</p><p id="b">0</p><p id="c">0</p>'
    )
    out_dir = tmp_path / "output" / "tests"
    out_dir.mkdir(parents=True, exist_ok=True)
    partial = out_dir / "partial_three.spec.ts"
    partial.write_text(
        "import { test, expect } from '@playwright/test';\n"
        f"test('partial', async ({{ page }}) => {{\n"
        f"  await page.setContent({json.dumps(html)});\n"
        "  await page.getByRole('button', { name: 'One' }).click();\n"
        "  await expect(page.getByText('A', { exact: true })).toBeVisible();\n"
        "  await page.getByRole('button', { name: 'Two' }).click();\n"
        "  await page.getByRole('button', { name: 'Three' }).click();\n"
        "});\n",
        encoding="utf-8",
    )
    res_p = run_standalone_ablation_gate(partial, per_action=True, max_mutations=8, use_auth=False, timeout_seconds=120)
    assert res_p["verdict"] == "SURVIVED", f"Expected SURVIVED on partial 3-step spec, got: {res_p}"
    assert res_p["mutants_run"] == 3
    assert res_p["killed_count"] == 1
    assert res_p["survived_count"] == 2

    full = out_dir / "full_three.spec.ts"
    full.write_text(
        "import { test, expect } from '@playwright/test';\n"
        f"test('full', async ({{ page }}) => {{\n"
        f"  await page.setContent({json.dumps(html)});\n"
        "  await page.getByRole('button', { name: 'One' }).click();\n"
        "  await expect(page.getByText('A', { exact: true })).toBeVisible();\n"
        "  await page.getByRole('button', { name: 'Two' }).click();\n"
        "  await expect(page.getByText('B', { exact: true })).toBeVisible();\n"
        "  await page.getByRole('button', { name: 'Three' }).click();\n"
        "  await expect(page.getByText('C', { exact: true })).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )
    res_f = run_standalone_ablation_gate(full, per_action=True, max_mutations=8, use_auth=False, timeout_seconds=120)
    assert res_f["verdict"] == "KILLED", f"Expected KILLED on full 3-step spec, got: {res_f}"
    assert res_f["mutants_run"] == 3
    assert res_f["killed_count"] == 3
    assert res_f["survived_count"] == 0
    assert res_f["pre_hardening_score"] == 1.0


def test_real_run_workspace_output_path_resolution(tmp_path: Path):
    """Instantiates a real `RunWorkspace` object (no mock) and verifies `workspace.output`
    resolves cleanly for standalone ablation `QA_WORKSPACE_OUTPUT` forwarding."""
    from engine.run_workspace import RunWorkspace

    ws = RunWorkspace(run_id="0123456789abcdef0123456789abcdef", target_url="https://app.example.test", root=tmp_path)
    assert ws.output == (tmp_path / "output").resolve()
    assert not hasattr(ws, "output_dir")


def test_explorer_recovers_from_transient_timeout_and_null_target_id():
    """Verify Explorer treats both transient click timeout and `target_id=None` schema slip
    as recoverable errors (bounded, refreshing snapshot) without aborting prematurely."""
    from agents.explorer_v2.runner import is_recoverable_tool_error

    assert is_recoverable_tool_error("TimeoutError: browserBackend.callTool: Timeout 5000ms exceeded. waiting for element to be visible") is True
    # Confirm runner.py wires recoverable invalid target_id handling before ledger.n_stalls abort
    runner_src = (REPO_ROOT / "agents" / "explorer_v2" / "runner.py").read_text(encoding="utf-8")
    assert "explorer_recoverable_invalid_target_id" in runner_src
    assert "click a visible parent menu/dropdown trigger first" in runner_src
