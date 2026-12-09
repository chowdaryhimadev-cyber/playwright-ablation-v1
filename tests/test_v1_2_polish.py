"""v1.2 Final Polish TDD Suite: toMatch Policy, Row-Scoped Raw-CSS Fallback, Distinct Props, & O1 Causal Delta."""
from __future__ import annotations

import asyncio


def test_v1_2_polish_assertion_policy_accepts_meaningful_poll_to_match_and_rejects_constant():
    """Test 1: assertion_policy accepts meaningful expect.poll(...).toMatch(...) for O1 and rejects constant self-assertions."""
    from utils.assertion_policy import inspect_assertions, inspect_outcome_assertion_coverage

    outcomes = [{"outcome_id": "O1", "requested": "Accept confirm dialog and verify message.", "assertion_required": True}]

    valid_spec = (
        "import { expect, test } from '@playwright/test';\n"
        "import { AlertsPage } from '../pages/alertsPage';\n"
        "test('alerts confirm', async ({ page }) => {\n"
        "  const alertsPage = new AlertsPage(page);\n"
        "  await alertsPage.executeWorkflow();\n"
        "  // [PROVENANCE: EXPLICIT_INTENT] O1: Verify handled dialog message\n"
        "  await expect.poll(() => alertsPage.dialogMessages.join('\\n')).toMatch(/Today\\s+is\\s+\\w+/i);\n"
        "});\n"
    )
    m_ok = inspect_assertions(valid_spec)
    cov_ok = inspect_outcome_assertion_coverage(valid_spec, outcomes, m_ok, ablation_verdict="KILLED")
    assert cov_ok["passed"] is True, f"Expected O1 coverage to pass for toMatch poll: {cov_ok}"

    fake_spec = (
        "import { expect, test } from '@playwright/test';\n"
        "test('fake constant match', async () => {\n"
        "  const runId = `${Date.now().toString(36)}`;\n"
        "  const uniqueUsername = `qa_user_${runId}`;\n"
        "  // [PROVENANCE: EXPLICIT_INTENT] O1: Fake self check\n"
        "  await expect(uniqueUsername).toMatch(/qa_user_/);\n"
        "});\n"
    )
    m_bad = inspect_assertions(fake_spec)
    cov_bad = inspect_outcome_assertion_coverage(fake_spec, outcomes, m_bad, ablation_verdict="KILLED")
    assert cov_bad["passed"] is False


def test_v1_2_polish_perception_raw_css_fallback_synthesizes_row_scoped_live_locator():
    """Test 2: Raw CSS fallback from browser_generate_locator synthesizes row-scoped locator and verifies count===1 live."""
    from agents.explorer_v2.perception import LosslessPerception

    expected_canonical = 'getByRole("row").filter({ hasText: "Username:" }).getByRole("textbox")'

    class _CssFallbackMCP:
        def __init__(self, cnt: int) -> None:
            self.cnt = cnt

        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_generate_locator":
                return '### Result\n`locator(\'[id="customer.username"]\')`\n### Ran'
            if name == "browser_run_code_unsafe":
                code = str(args.get("code") or "")
                if expected_canonical in code:
                    return f"### Result\n{self.cnt}\n### Ran"
                return "### Result\n0\n### Ran"
            return ""

    # count == 1 -> verified live_captured
    perc_ok = LosslessPerception(_CssFallbackMCP(1), "https://example.com/register")
    tgt_ok = {
        "ref": "e95",
        "role": "textbox",
        "name": "textbox",
        "container": {"role": "row", "anchor": "Username:"},
        "container_anchor_text": "Username:",
    }
    asyncio.run(perc_ok.capture_and_verify_locator(tgt_ok))
    assert tgt_ok["captured_locator_verified"] is True
    assert tgt_ok["captured_locator_count"] == 1
    assert tgt_ok["captured_locator"] == expected_canonical

    # count == 2 -> fails closed (False)
    perc_amb = LosslessPerception(_CssFallbackMCP(2), "https://example.com/register")
    tgt_amb = dict(tgt_ok)
    tgt_amb.pop("captured_locator", None)
    tgt_amb.pop("captured_locator_verified", None)
    tgt_amb.pop("captured_locator_count", None)
    asyncio.run(perc_amb.capture_and_verify_locator(tgt_amb))
    assert tgt_amb["captured_locator_verified"] is False
    assert tgt_amb["captured_locator_count"] == 2


def test_v1_2_polish_row_scoped_unnamed_registration_inputs_stay_distinct_and_bind_unique_username():
    """Test 3: 3 unnamed row-scoped registration inputs stay distinct (zero collapse) and auto-bind uniqueUsername."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    s0 = (
        '- heading "Register" [ref=e1]\n'
        '- table:\n'
        '  - row:\n    - cell "First Name:"\n    - cell:\n      - textbox [ref=e2]\n'
        '  - row:\n    - cell "Username:"\n    - cell:\n      - textbox [ref=e3]\n'
        '  - row:\n    - cell "Password:"\n    - cell:\n      - textbox [ref=e4]\n'
        '  - row:\n    - cell:\n      - button "Register" [ref=e5]\n'
    )
    s1 = '- heading "Account Created" [ref=e6]\n- paragraph [ref=e7]: Your account was created successfully.\n'
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/register",
        "final_url": "https://example.com/register",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "Alex",
                "target": {
                    "role": "textbox",
                    "name": "",
                    "captured_locator": 'getByRole("row").filter({ hasText: "First Name:" }).getByRole("textbox")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                    "container": {"role": "row", "anchor": "First Name:"},
                    "container_anchor_text": "First Name:",
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 1,
                "action": "type",
                "value": "qa_reg_user99",
                "target": {
                    "role": "textbox",
                    "name": "",
                    "captured_locator": 'getByRole("row").filter({ hasText: "Username:" }).getByRole("textbox")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                    "container": {"role": "row", "anchor": "Username:"},
                    "container_anchor_text": "Username:",
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 2,
                "action": "type",
                "value": "SyntheticPass99!",
                "target": {
                    "role": "textbox",
                    "name": "",
                    "captured_locator": 'getByRole("row").filter({ hasText: "Password:" }).getByRole("textbox")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                    "container": {"role": "row", "anchor": "Password:"},
                    "container_anchor_text": "Password:",
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 3,
                "action": "click",
                "target": {
                    "role": "button",
                    "name": "Register",
                    "captured_locator": 'getByRole("button", { name: "Register" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/register",
        class_name="RegisterRowPage",
        test_title="FR-V12-P3: Register with unnamed row-scoped inputs.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Register account and verify creation.", "assertion_required": True}],
        base_url="https://example.com/register",
    )
    textbox_locs = [l for l in ir.locators if l.role == "textbox"]
    assert len(textbox_locs) == 3
    assert all(l.locator_source == "live_captured" for l in textbox_locs)
    uniq_vars = [rv for rv in ir.runtime_vars if rv.source == "unique_value"]
    assert len(uniq_vars) == 1
    assert uniq_vars[0].var_name == "uniqueUsername"


def test_v1_2_polish_o2_readback_does_not_shadow_o1_explicit_intent_causal_delta():
    """Test 4: O2 persistence readback MUST NOT shadow O1 EXPLICIT_INTENT causal-delta confirmation assertion."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    s0 = (
        '- heading "Signing up is easy!" [ref=e1]\n'
        '- textbox "First Name" [ref=e2]\n'
        '- button "Register" [ref=e3]\n'
    )
    s1 = (
        '- paragraph [ref=e4]: Welcome Test User\n'
        '- heading "Account Services" [level=2] [ref=e5]\n'
        '- paragraph [ref=e6]: Your account was created successfully. You are now logged in.\n'
    )
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/register",
        "final_url": "https://example.com/register",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "Test",
                "target": {"role": "textbox", "name": "First Name"},
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Register"},
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/register",
        class_name="RegisterConfirmPage",
        test_title="FR-V12-P4: Register and verify confirmation.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify account creation confirmation appears.", "assertion_required": True}],
        base_url="https://example.com/register",
    )
    o1_explicit = [
        c.assertion
        for c in ir.spec_flow
        if c.step_type == "assertion"
        and c.assertion is not None
        and c.assertion.obligation_id == "O1"
        and c.assertion.provenance.value == "EXPLICIT_INTENT"
    ]
    assert len(o1_explicit) >= 1, f"Expected EXPLICIT_INTENT O1 assertion, got: {[c.assertion for c in ir.spec_flow if c.assertion]}"


def test_v1_2_polish_distinct_pom_property_names_and_o1_dynamic_username_rebinding(tmp_path):
    """Test 5: Unnamed row-scoped inputs get semantic POM names (firstNameTextbox/usernameTextbox/passwordTextbox) and O1 Welcome heading rebinds dynamically to uniqueUsername."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files

    s0 = (
        '- heading "Signing up is easy!" [ref=e1]\n'
        '- table:\n'
        '  - row:\n    - cell "First Name:"\n    - cell:\n      - textbox [ref=e2]\n'
        '  - row:\n    - cell "Username:"\n    - cell:\n      - textbox [ref=e3]\n'
        '  - row:\n    - cell "Password:"\n    - cell:\n      - textbox [ref=e4]\n'
        '  - row:\n    - cell:\n      - button "Register" [ref=e5]\n'
    )
    s1 = (
        '- paragraph [ref=e6]: Welcome Test User\n'
        '- heading "Welcome qa_dyn_777" [level=1] [ref=e7]\n'
        '- paragraph [ref=e8]: Your account was created successfully.\n'
    )
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/register",
        "final_url": "https://example.com/register",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "Test",
                "target": {
                    "role": "textbox",
                    "name": "",
                    "captured_locator": 'getByRole("row").filter({ hasText: "First Name:" }).getByRole("textbox")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                    "container": {"role": "row", "anchor": "First Name:"},
                    "container_anchor_text": "First Name:",
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 1,
                "action": "type",
                "value": "qa_dyn_777",
                "target": {
                    "role": "textbox",
                    "name": "",
                    "captured_locator": 'getByRole("row").filter({ hasText: "Username:" }).getByRole("textbox")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                    "container": {"role": "row", "anchor": "Username:"},
                    "container_anchor_text": "Username:",
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 2,
                "action": "type",
                "value": "SyntheticPass77!",
                "target": {
                    "role": "textbox",
                    "name": "",
                    "captured_locator": 'getByRole("row").filter({ hasText: "Password:" }).getByRole("textbox")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                    "container": {"role": "row", "anchor": "Password:"},
                    "container_anchor_text": "Password:",
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 3,
                "action": "click",
                "target": {
                    "role": "button",
                    "name": "Register",
                    "captured_locator": 'getByRole("button", { name: "Register" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/register",
        class_name="RegisterFullPage",
        test_title="FR-V12-P5: Register with row-scoped fields and verify Welcome heading.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify the account creation welcome message appears.", "assertion_required": True}],
        base_url="https://example.com/register",
    )
    prop_names = {l.property_name for l in ir.locators}
    assert "firstNameTextbox" in prop_names
    assert "usernameTextbox" in prop_names
    assert "passwordTextbox" in prop_names

    pom_p = tmp_path / "pages" / "registerFullPage.ts"
    spec_p = tmp_path / "tests" / "registerFull.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    assert "uniqueUsername" in spec_code
    assert "qa_dyn_777" not in spec_code
    o1_explicit = [
        c.assertion
        for c in ir.spec_flow
        if c.step_type == "assertion"
        and c.assertion is not None
        and c.assertion.obligation_id == "O1"
        and c.assertion.provenance.value == "EXPLICIT_INTENT"
    ]
    assert len(o1_explicit) >= 1
