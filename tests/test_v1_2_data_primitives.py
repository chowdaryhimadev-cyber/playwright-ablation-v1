"""v1.2 Step 3 TDD Suite: Typed unique_value & external_fixture Data Primitives."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest


def test_v1_2_unique_value_signup_emits_runtime_vars_and_passes_ast_rule8(tmp_path):
    """Test 1: Registration trace emits unique_value runtime vars for username & email, passes AST Rule 8 and tsc."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files

    s0 = (
        '- heading "Register Account" [ref=e1]\n'
        '- textbox "Username" [ref=e2]\n'
        '- textbox "Email" [ref=e3]\n'
        '- textbox "Password" [ref=e4]\n'
        '- textbox "Confirm Password" [ref=e5]\n'
        '- button "Register" [ref=e6]\n'
    )
    s1 = s0 + '- heading "Welcome qa_alice_123" [ref=e7]\n'
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/register",
        "final_url": "https://example.com/register",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "qa_alice_123",
                "target": {"role": "textbox", "name": "Username"},
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 1,
                "action": "type",
                "value": "qa_alice_123@example.test",
                "target": {"role": "textbox", "name": "Email"},
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 2,
                "action": "type",
                "value": "SyntheticPass99!",
                "target": {"role": "textbox", "name": "Password"},
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 3,
                "action": "type",
                "value": "SyntheticPass99!",
                "target": {"role": "textbox", "name": "Confirm Password"},
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
            {
                "sequence": 4,
                "action": "click",
                "target": {"role": "button", "name": "Register"},
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/register",
        class_name="RegisterPage",
        test_title="FR-V12-S3-1: Register new account and verify welcome heading.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Register a new account and verify Welcome heading.", "assertion_required": True}],
        base_url="https://example.com/register",
    )
    assert len(ir.runtime_vars) >= 2
    sources = {rv.source for rv in ir.runtime_vars}
    assert "unique_value" in sources

    pom_p = tmp_path / "pages" / "registerPage.ts"
    spec_p = tmp_path / "tests" / "register.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    assert "Date.now().toString(36)" in spec_code
    assert "@example.test`" in spec_code
    assert "qa_alice_123" not in spec_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"


def test_v1_2_login_form_does_not_randomize_credentials():
    """Test 2: Ordinary login form (no registration intent) must NEVER emit unique_value runtime vars."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    s0 = (
        '- heading "Sign In" [ref=e1]\n'
        '- textbox "Username" [ref=e2]\n'
        '- textbox "Password" [ref=e3]\n'
        '- button "Log In" [ref=e4]\n'
    )
    s1 = '- heading "Dashboard" [ref=e5]\n'
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/login",
        "final_url": "https://example.com/dashboard",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "existing_user",
                "target": {"role": "textbox", "name": "Username"},
                "before_url": "https://example.com/login",
                "after_url": "https://example.com/login",
            },
            {
                "sequence": 1,
                "action": "type",
                "value": "ExistingPass1!",
                "target": {"role": "textbox", "name": "Password"},
                "before_url": "https://example.com/login",
                "after_url": "https://example.com/login",
            },
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "button", "name": "Log In"},
                "before_url": "https://example.com/login",
                "after_url": "https://example.com/dashboard",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/login",
        class_name="LoginPage",
        test_title="FR-V12-S3-2: Log in to existing account.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Log in and verify Dashboard.", "assertion_required": True}],
        base_url="https://example.com/login",
    )
    assert not any(rv.source == "unique_value" for rv in ir.runtime_vars)


def test_v1_2_external_fixture_emits_fail_closed_env_guard(tmp_path):
    """Test 3: Required external_fixture (OTP/MFA) emits fail-closed process.env guard and fails Playwright cleanly when unset."""
    from utils.base_pom_templates import ensure_base_pom_files
    from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files

    data_url = (
        "data:text/html,"
        "<label for='otp'>OTP Code</label><input id='otp' aria-label='OTP Code' />"
        "<button onclick=\"document.getElementById('msg').textContent='Verified'\">Verify</button>"
        "<div id='msg'></div>"
    )
    s0 = '- textbox "OTP Code" [ref=e1]\n- button "Verify" [ref=e2]\n'
    s1 = s0 + '- status [ref=e3]: Verified\n'
    trace = {
        "status": "observed",
        "entry_url": data_url,
        "final_url": data_url,
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "123456",
                "target": {"role": "textbox", "name": "OTP Code"},
                "before_url": data_url,
                "after_url": data_url,
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Verify"},
                "before_url": data_url,
                "after_url": data_url,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="otp_verify",
        class_name="OtpVerifyPage",
        test_title="FR-V12-S3-3: Submit OTP code and verify.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Verified status.", "assertion_required": True}],
        base_url=data_url,
    )
    ext_vars = [rv for rv in ir.runtime_vars if rv.source == "external_fixture"]
    assert len(ext_vars) == 1
    assert ext_vars[0].required is True
    assert ext_vars[0].env_var == "QA_OTP_CODE"

    pom_p = tmp_path / "pages" / "otpVerifyPage.ts"
    spec_p = tmp_path / "tests" / "otpVerify.spec.ts"
    pom_p.parent.mkdir(parents=True, exist_ok=True)
    spec_p.parent.mkdir(parents=True, exist_ok=True)
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))

    spec_code = spec_p.read_text(encoding="utf-8")
    assert "process.env.QA_OTP_CODE" in spec_code
    assert "Missing required external fixture env var: QA_OTP_CODE" in spec_code

    ast_res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ast_res.returncode == 0, f"AST validator failed: {ast_res.stdout}\n{ast_res.stderr}"

    # Execute spec under Playwright inside repo qa-artifacts (inherits package.json ESM + node_modules)
    import shutil
    import uuid

    repo = Path(__file__).resolve().parents[1]
    stage = repo / "qa-artifacts" / f".tmp_otp_{uuid.uuid4().hex[:8]}"
    try:
        (stage / "pages").mkdir(parents=True, exist_ok=True)
        (stage / "tests").mkdir(parents=True, exist_ok=True)
        ensure_base_pom_files(stage / "pages")
        shutil.copy2(pom_p, stage / "pages" / pom_p.name)
        shutil.copy2(spec_p, stage / "tests" / spec_p.name)
        cfg = stage / "playwright.config.mjs"
        cfg.write_text(
            "import { defineConfig } from '@playwright/test';\n"
            "export default defineConfig({ testDir: 'tests', use: { headless: true } });\n",
            encoding="utf-8",
        )
        env = dict(os.environ, NODE_PATH=str(repo / "node_modules"))
        env.pop("QA_OTP_CODE", None)
        pw_res = subprocess.run(
            ["node", str(repo / "node_modules" / "@playwright" / "test" / "cli.js"), "test", "-c", str(cfg), "--reporter=line"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert pw_res.returncode != 0
        assert "Missing required external fixture env var: QA_OTP_CODE" in (pw_res.stdout + pw_res.stderr)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def test_v1_2_unique_value_in_dom_assertion_passes_manifest_while_self_assertion_rejected():
    """Test 4: DOM assertion with uniqueUsername passes manifest; fake self-assertion on uniqueUsername is rejected."""
    valid_spec = (
        "import { expect, test } from '@playwright/test';\n"
        "import { SignupPage } from '../pages/signupPage';\n"
        "test('signup', async ({ page }) => {\n"
        "  const runId = `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;\n"
        "  const uniqueUsername = `qa_user_${runId}`;\n"
        "  const signupPage = new SignupPage(page);\n"
        "  await signupPage.executeWorkflow(uniqueUsername);\n"
        "  // [PROVENANCE: EXPLICIT_INTENT] O1: Verify welcome text\n"
        "  await expect(signupPage.welcomeText).toContainText(uniqueUsername);\n"
        "});\n"
    )
    res_ok = subprocess.run(
        ["node", "validators/assertion_manifest.js"],
        input=valid_spec,
        capture_output=True,
        text=True,
        check=True,
    )
    m_ok = json.loads(res_ok.stdout)
    assert m_ok["quality_passed"] is True
    assert m_ok["tests"][0]["assertions"][0]["meaningful"] is True

    fake_spec = (
        "import { expect, test } from '@playwright/test';\n"
        "test('fake self assert', async () => {\n"
        "  const runId = `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;\n"
        "  const uniqueUsername = `qa_user_${runId}`;\n"
        "  // [PROVENANCE: EXPLICIT_INTENT] O1: Fake self check\n"
        "  await expect(uniqueUsername).toContain('qa_');\n"
        "});\n"
    )
    res_bad = subprocess.run(
        ["node", "validators/assertion_manifest.js"],
        input=fake_spec,
        capture_output=True,
        text=True,
        check=True,
    )
    m_bad = json.loads(res_bad.stdout)
    assert m_bad["quality_passed"] is False
    assert m_bad["tests"][0]["assertions"][0]["meaningful"] is False


def test_v1_2_paired_fields_share_single_value_and_never_mismatch():
    """Test 5: Email + Confirm Email bind to ONE uniqueEmail var; Password + Confirm Password share identical deterministic value."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    s0 = (
        '- heading "Create Account" [ref=e1]\n'
        '- textbox "Email" [ref=e2]\n'
        '- textbox "Confirm Email" [ref=e3]\n'
        '- textbox "Password" [ref=e4]\n'
        '- textbox "Confirm Password" [ref=e5]\n'
        '- button "Create Account" [ref=e6]\n'
    )
    s1 = s0 + '- status [ref=e7]: Account created\n'
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/signup",
        "final_url": "https://example.com/signup",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {"sequence": 0, "action": "type", "value": "qa_bob@example.test", "target": {"role": "textbox", "name": "Email"}, "before_url": "https://example.com/signup", "after_url": "https://example.com/signup"},
            {"sequence": 1, "action": "type", "value": "qa_bob@example.test", "target": {"role": "textbox", "name": "Confirm Email"}, "before_url": "https://example.com/signup", "after_url": "https://example.com/signup"},
            {"sequence": 2, "action": "type", "value": "SyntheticPass42!", "target": {"role": "textbox", "name": "Password"}, "before_url": "https://example.com/signup", "after_url": "https://example.com/signup"},
            {"sequence": 3, "action": "type", "value": "SyntheticPass42!", "target": {"role": "textbox", "name": "Confirm Password"}, "before_url": "https://example.com/signup", "after_url": "https://example.com/signup"},
            {"sequence": 4, "action": "click", "target": {"role": "button", "name": "Create Account"}, "before_url": "https://example.com/signup", "after_url": "https://example.com/signup"},
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/signup",
        class_name="SignupPage",
        test_title="FR-V12-S3-5: Paired email and password fields stay consistent.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Account created.", "assertion_required": True}],
        base_url="https://example.com/signup",
    )
    email_vars = [rv for rv in ir.runtime_vars if rv.source == "unique_value"]
    assert len(email_vars) == 1
    fill_steps = [s for s in ir.methods[0].steps if s.kind.value == "fill"]
    assert fill_steps[0].input_param_name == email_vars[0].var_name
    assert fill_steps[1].input_param_name == email_vars[0].var_name
    assert fill_steps[2].input_param_name is None
    assert fill_steps[3].input_param_name is None
    assert fill_steps[2].default_test_value == fill_steps[3].default_test_value


def test_v1_2_ir_ablation_kills_unique_value_signup_flow_with_zero_reference_error(tmp_path):
    """Test 6: IR-level ablation on a unique_value signup flow returns KILLED with zero ReferenceError / TS2554."""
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
        RuntimeVarIR,
        SpecCallIR,
        TestPlanIR,
        UniqueValueShape,
        ValueSourceKind,
    )
    from utils.base_pom_templates import ensure_base_pom_files
    from utils.ir_compiler import emit_test_plan_to_files
    from validators.action_ablation import run_action_ablation

    data_url = (
        "data:text/html,"
        "<label for='u'>Username</label><input id='u' aria-label='Username' />"
        "<button onclick=\"document.getElementById('w').textContent='Welcome ' + document.getElementById('u').value\">Register</button>"
        "<div id='w'>Guest</div>"
    )
    plan = TestPlanIR(
        module_name="signup_ablate",
        pom_class_name="SignupAblatePage",
        pom_instance_name="signupAblatePage",
        test_title="FR-V12-S3-6: Register unique username and verify welcome banner.",
        base_url_fallback=data_url,
        runtime_vars=[
            RuntimeVarIR(var_name="uniqueUsername", source="unique_value", unique_shape=UniqueValueShape.USERNAME, prefix="qa"),
        ],
        locators=[
            LocatorChainIR(property_name="usernameBox", role="textbox", match_mode=MatchMode.EXACT, value="Username"),
            LocatorChainIR(property_name="registerBtn", role="button", match_mode=MatchMode.EXACT, value="Register"),
            LocatorChainIR(property_name="welcomeBanner", match_mode=MatchMode.TEXT_SUBSTRING, value="Welcome"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=["uniqueUsername"],
                steps=[
                    ActionStepIR(
                        kind=ActionKind.FILL,
                        target_property="usernameBox",
                        input_param_name="uniqueUsername",
                        value_source=ValueSourceKind.UNIQUE_VALUE,
                        action_role=ActionRole.BUSINESS_MUTATION,
                    ),
                    ActionStepIR(
                        kind=ActionKind.CLICK,
                        target_property="registerBtn",
                        action_role=ActionRole.BUSINESS_MUTATION,
                    ),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path=data_url),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow", pom_args=[""], pom_var_args=["uniqueUsername"]),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify welcome banner contains unique username",
                    kind=AssertionKind.TO_CONTAIN_TEXT,
                    target_property="welcomeBanner",
                    expected_var_name="uniqueUsername",
                ),
            ),
        ],
    )

    out_dir = tmp_path / "output"
    pom_p = out_dir / "pages" / "signupAblatePage.ts"
    spec_p = out_dir / "tests" / "signupAblate.spec.ts"
    ir_p = out_dir / "ir" / "signupAblate.test_plan_ir.json"
    pom_p.parent.mkdir(parents=True, exist_ok=True)
    spec_p.parent.mkdir(parents=True, exist_ok=True)
    ir_p.parent.mkdir(parents=True, exist_ok=True)
    ensure_base_pom_files(pom_p.parent)
    emit_test_plan_to_files(plan, str(pom_p), str(spec_p))
    ir_p.write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    res = run_action_ablation(spec_p, pom_p, normal_passed=True, timeout_seconds=45, ir_path=ir_p)
    assert res["ablation_engine"] == "ir"
    assert res["verdict"] == "KILLED"


def test_v1_2_multistep_reuse_wrapped_to_have_text_and_missing_fixture_ablation_error(tmp_path):
    """Test 7: Register -> Login reuses one uniqueUsername, preserves 'Welcome ' prefix in toHaveText, and missing fixture classifies as ERROR."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files
    from validators.action_ablation import classify_ablation_outcome

    s0 = '- heading "Register" [ref=e1]\n- textbox "Username" [ref=e2]\n- button "Register" [ref=e3]\n'
    s1 = '- heading "Sign In" [ref=e4]\n- textbox "Login Username" [ref=e5]\n- button "Log In" [ref=e6]\n'
    s2 = '- status [ref=e7]: Welcome qa_multi_99\n'
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/register",
        "final_url": "https://example.com/overview",
        "snapshots": {"initial": s0, "final": s2},
        "actions": [
            {"sequence": 0, "action": "type", "value": "qa_multi_99", "target": {"role": "textbox", "name": "Username"}, "before_url": "https://example.com/register", "after_url": "https://example.com/register", "before_snapshot": s0, "after_snapshot": s0},
            {"sequence": 1, "action": "click", "target": {"role": "button", "name": "Register"}, "before_url": "https://example.com/register", "after_url": "https://example.com/login", "before_snapshot": s0, "after_snapshot": s1},
            {"sequence": 2, "action": "type", "value": "qa_multi_99", "target": {"role": "textbox", "name": "Login Username"}, "before_url": "https://example.com/login", "after_url": "https://example.com/login", "before_snapshot": s1, "after_snapshot": s1},
            {"sequence": 3, "action": "click", "target": {"role": "button", "name": "Log In"}, "before_url": "https://example.com/login", "after_url": "https://example.com/overview", "before_snapshot": s1, "after_snapshot": s2},
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/register",
        class_name="RegisterLoginPage",
        test_title="FR-V12-S3-7: Register then log in with same unique username.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Register account, log in, and verify Welcome status message.", "assertion_required": True}],
        base_url="https://example.com/register",
    )
    uniq_vars = [rv for rv in ir.runtime_vars if rv.source == "unique_value"]
    assert len(uniq_vars) == 1
    var_name = uniq_vars[0].var_name
    fill_steps = [st for m in ir.methods for st in m.steps if st.kind.value == "fill"]
    assert len(fill_steps) == 2
    assert fill_steps[0].input_param_name == var_name
    assert fill_steps[1].input_param_name == var_name

    # Also verify wrapped toHaveText preserves "Welcome " prefix with expected_var_name
    from schemas.test_plan_ir import AssertionIR, AssertionKind, LocatorChainIR, MatchMode, ProvenanceTag, SpecCallIR

    ir.locators.append(
        LocatorChainIR(property_name="welcomeBanner", role="status", match_mode=MatchMode.REGEX, value=r"^Welcome\s+\S+$")
    )
    ir.spec_flow.append(
        SpecCallIR(
            step_type="assertion",
            assertion=AssertionIR(
                obligation_id="O2",
                provenance=ProvenanceTag.EXPLICIT_INTENT,
                description="Verify wrapped Welcome banner",
                kind=AssertionKind.TO_HAVE_TEXT,
                target_property="welcomeBanner",
                expected_var_name=var_name,
                expected_prefix="Welcome ",
            ),
        )
    )

    pom_p = tmp_path / "pages" / "registerLoginPage.ts"
    spec_p = tmp_path / "tests" / "registerLogin.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    assert f"toHaveText(`Welcome ${{{var_name}}}`)" in spec_code
    assert "qa_multi_99" not in spec_code

    # Mandatory Fix 3: missing required external fixture env var MUST classify as ERROR, never KILLED
    verdict, coupled = classify_ablation_outcome(
        returncode=1,
        combined_output=(
            "Error: Missing required external fixture env var: QA_OTP_CODE\n"
            "  at tests/otp.spec.ts:9:24\n"
            "  await expect(otpPage.status).toBeVisible();\n"
        ),
    )
    assert verdict == "ERROR"
    assert coupled is False
