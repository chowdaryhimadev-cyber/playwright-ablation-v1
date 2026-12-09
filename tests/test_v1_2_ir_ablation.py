"""v1.2 Step 2 TDD Suite: IR-Level Action Ablation with ablated flag, typed ActionRole, and anchored crash detection."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest


def test_v1_2_ir_ablation_full_workflow_emits_valid_ts_and_kills_real_action(tmp_path):
    """Test 1: IR-level full_workflow ablation marks steps ablated=True, emits valid TS, and kills a non-vacuous assertion."""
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
    from utils.ir_compiler import emit_test_plan_to_files
    from validators.action_ablation import run_action_ablation

    data_url = (
        "data:text/html,"
        "<button onclick=\"document.getElementById('out').textContent='Updated'\">Apply</button>"
        "<div id='out'>Initial</div>"
    )
    plan = TestPlanIR(
        module_name="demo_action",
        pom_class_name="DemoActionPage",
        pom_instance_name="demoActionPage",
        test_title="FR-V12-IR-1: Click Apply and verify Updated.",
        base_url_fallback=data_url,
        locators=[
            LocatorChainIR(property_name="applyButton", role="button", match_mode=MatchMode.EXACT, value="Apply"),
            LocatorChainIR(property_name="updatedText", match_mode=MatchMode.TEXT_EXACT, value="Updated"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=[],
                steps=[
                    ActionStepIR(kind=ActionKind.CLICK, target_property="applyButton", action_role=ActionRole.BUSINESS_MUTATION),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path=data_url),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify Updated is visible",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="updatedText",
                ),
            ),
        ],
    )

    out_dir = tmp_path / "output"
    pom_path = out_dir / "pages" / "demoActionPage.ts"
    spec_path = out_dir / "tests" / "demoAction.spec.ts"
    ir_path = out_dir / "ir" / "demoAction.test_plan_ir.json"
    pom_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    ir_path.parent.mkdir(parents=True, exist_ok=True)

    # Copy BasePage/BaseComponent so emitted Page Object compiles under Playwright
    repo = Path(__file__).resolve().parents[1]
    from utils.base_pom_templates import ensure_base_pom_files
    ensure_base_pom_files(pom_path.parent)

    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    ir_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")

    res = run_action_ablation(spec_path, pom_path, normal_passed=True, timeout_seconds=45, ir_path=ir_path)
    assert res["ablation_engine"] == "ir"
    assert res["verdict"] == "KILLED"
    assert res["ablated_lines"], "Expected IR ablated step descriptions"
    assert any("applyButton" in ln for ln in res["ablated_lines"])


def test_v1_2_ir_ablation_business_mode_preserves_navigation_and_login_setup():
    """Test 2: business_action mode marks ONLY BUSINESS_MUTATION steps ablated=True, preserving LOGIN_SETUP and NAVIGATION."""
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
    from validators.action_ablation import ablate_test_plan_ir

    plan = TestPlanIR(
        module_name="shop_flow",
        pom_class_name="ShopFlowPage",
        pom_instance_name="shopFlowPage",
        test_title="FR-V12-IR-2: Login, navigate, add item, open cart.",
        base_url_fallback="https://example.com/",
        locators=[
            LocatorChainIR(property_name="userBox", role="textbox", match_mode=MatchMode.EXACT, value="Username"),
            LocatorChainIR(property_name="signInBtn", role="button", match_mode=MatchMode.EXACT, value="Sign In"),
            LocatorChainIR(property_name="catalogTab", role="link", match_mode=MatchMode.EXACT, value="Catalog"),
            LocatorChainIR(property_name="primaryAction", role="button", match_mode=MatchMode.EXACT, value="Add"),
            LocatorChainIR(property_name="bagLink", role="link", match_mode=MatchMode.EXACT, value="Bag"),
            LocatorChainIR(property_name="itemText", match_mode=MatchMode.TEXT_EXACT, value="Widget"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=[],
                steps=[
                    ActionStepIR(kind=ActionKind.FILL, target_property="userBox", default_test_value="alice", action_role=ActionRole.LOGIN_SETUP),
                    ActionStepIR(kind=ActionKind.CLICK, target_property="signInBtn", action_role=ActionRole.LOGIN_SETUP),
                    ActionStepIR(kind=ActionKind.CLICK, target_property="catalogTab", action_role=ActionRole.NAVIGATION),
                    ActionStepIR(kind=ActionKind.CLICK, target_property="primaryAction", action_role=ActionRole.BUSINESS_MUTATION),
                    ActionStepIR(kind=ActionKind.CLICK, target_property="bagLink", action_role=ActionRole.NAVIGATION),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="https://example.com/"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify Widget visible",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="itemText",
                ),
            ),
        ],
    )

    mutated, ablated = ablate_test_plan_ir(plan, mode="business_action")
    steps = mutated.methods[0].steps
    assert len(steps) == 5  # Mandatory Fix 1: never delete steps
    assert steps[0].ablated is False  # LOGIN_SETUP preserved
    assert steps[1].ablated is False  # LOGIN_SETUP preserved
    assert steps[2].ablated is False  # NAVIGATION preserved
    assert steps[3].ablated is True   # BUSINESS_MUTATION ablated
    assert steps[4].ablated is False  # NAVIGATION preserved
    assert len(ablated) == 1
    assert "primaryAction" in ablated[0]


def test_v1_2_ir_ablation_preserves_scaffolding_and_dialog_listeners():
    """Test 3: HANDLE_DIALOG defaults to ActionRole.SCAFFOLDING and stays un-ablated while triggering click is ablated."""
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
    from validators.action_ablation import ablate_test_plan_ir

    dlg_step = ActionStepIR(kind=ActionKind.HANDLE_DIALOG, target_property="", dialog_action="accept")
    assert dlg_step.action_role == ActionRole.SCAFFOLDING

    plan = TestPlanIR(
        module_name="dlg_flow",
        pom_class_name="DlgFlowPage",
        pom_instance_name="dlgFlowPage",
        test_title="FR-V12-IR-3: Confirm dialog.",
        base_url_fallback="https://example.com/dlg",
        locators=[
            LocatorChainIR(property_name="confirmBtn", role="button", match_mode=MatchMode.EXACT, value="Confirm"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=[],
                steps=[
                    dlg_step,
                    ActionStepIR(kind=ActionKind.CLICK, target_property="confirmBtn"),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="https://example.com/dlg"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify dialog accepted",
                    kind=AssertionKind.TO_CONTAIN_DIALOG_MESSAGE,
                    expected_regex_pattern="Confirmed",
                ),
            ),
        ],
    )

    mutated, ablated = ablate_test_plan_ir(plan, mode="full_workflow")
    assert mutated.methods[0].steps[0].ablated is False  # SCAFFOLDING preserved
    assert mutated.methods[0].steps[1].ablated is True   # BUSINESS_MUTATION ablated
    assert len(ablated) == 1


def test_v1_2_classify_ablation_rejects_reference_error_and_ts_compile_crash_as_error_not_killed():
    """Test 4: Anchored ReferenceError/TypeError/TSError/TS2304 crashes return ERROR (never fake KILLED, even with expect() in code frame)."""
    from validators.action_ablation import classify_ablation_outcome

    crash_outputs = [
        (
            "1) spec.ts:12:5\n"
            "  ReferenceError: acctId is not defined\n"
            "  12 | await expect(page.getByText(acctId)).toBeVisible();\n"
        ),
        (
            "Error: Transform failed with 1 error:\n"
            "pages/demoPage.ts:15:10: ERROR: Unexpected token\n"
            "  await expect(demoPage.status).toBeVisible();\n"
        ),
        (
            "TSError: ⨯ Unable to compile TypeScript:\n"
            "tests/demo.spec.ts(10,3): error TS2554: Expected 0 arguments, but got 1.\n"
        ),
        (
            "  TypeError: Cannot read properties of undefined (reading 'click')\n"
            "  at DemoPage.executeWorkflow (pages/demoPage.ts:14:25)\n"
        ),
    ]
    for out in crash_outputs:
        verdict, coupled = classify_ablation_outcome(returncode=1, combined_output=out)
        assert verdict == "ERROR", f"Expected ERROR for crash output, got {verdict}: {out}"
        assert coupled is False


def test_v1_2_ir_ablation_handles_runtime_expression_and_non_regex_property_name(tmp_path):
    """Test 5: Non-standard property name (no regex keyword) tagged BUSINESS_MUTATION is ablated cleanly via IR and passes AST."""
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
    from utils.ir_compiler import emit_test_plan_to_files
    from validators.action_ablation import ablate_test_plan_ir

    plan = TestPlanIR(
        module_name="dyn_ctrl",
        pom_class_name="DynCtrlPage",
        pom_instance_name="dynCtrlPage",
        test_title="FR-V12-IR-5: Fill dynamic field and click non-standard property name.",
        base_url_fallback="https://example.com/dyn",
        locators=[
            LocatorChainIR(property_name="widgetAlphaLink", role="button", match_mode=MatchMode.EXACT, value="Run"),
            LocatorChainIR(property_name="doneText", match_mode=MatchMode.TEXT_EXACT, value="Done"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=[],
                steps=[
                    # Property name ends in 'Link' (would fool _NAV_ONLY_PROP_RE!), but IR action_role is BUSINESS_MUTATION
                    ActionStepIR(kind=ActionKind.CLICK, target_property="widgetAlphaLink", action_role=ActionRole.BUSINESS_MUTATION),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="https://example.com/dyn"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify Done",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="doneText",
                ),
            ),
        ],
    )

    mutated, ablated = ablate_test_plan_ir(plan, mode="business_action")
    assert len(ablated) == 1
    assert mutated.methods[0].steps[0].ablated is True

    pom_p = tmp_path / "pages" / "dynCtrlPage.ts"
    spec_p = tmp_path / "tests" / "dynCtrl.spec.ts"
    emit_test_plan_to_files(mutated, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    assert "// [ABLATED] click(widgetAlphaLink)" in pom_code
    assert "await this.widgetAlphaLink.click();" not in pom_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed on ablated IR output: {res.stdout}\n{res.stderr}"


def test_v1_2_ir_ablation_destination_routed_mutant_emits_typed_navigate_step(tmp_path):
    """Test 6: Destination-routed business mutant replaces trailing NAVIGATION step with typed NAVIGATE_TO_DEST."""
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
    from utils.ir_compiler import emit_test_plan_to_files
    from validators.action_ablation import ablate_test_plan_ir

    plan = TestPlanIR(
        module_name="cart_dest",
        pom_class_name="CartDestPage",
        pom_instance_name="cartDestPage",
        test_title="FR-V12-IR-6: Add item then follow modal cart link.",
        base_url_fallback="https://example.com/products",
        locators=[
            LocatorChainIR(property_name="addBtn", role="button", match_mode=MatchMode.EXACT, value="Add"),
            LocatorChainIR(property_name="viewCartLink", role="link", match_mode=MatchMode.EXACT, value="View Cart"),
            LocatorChainIR(property_name="itemText", match_mode=MatchMode.TEXT_EXACT, value="Item A"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=[],
                steps=[
                    ActionStepIR(kind=ActionKind.CLICK, target_property="addBtn", action_role=ActionRole.BUSINESS_MUTATION),
                    ActionStepIR(kind=ActionKind.CLICK, target_property="viewCartLink", action_role=ActionRole.NAVIGATION),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="https://example.com/products"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify Item A in cart",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="itemText",
                ),
            ),
        ],
    )

    mutated, ablated = ablate_test_plan_ir(plan, mode="business_action", dest_path="/view_cart")
    assert mutated.methods[0].steps[0].ablated is True
    assert mutated.methods[0].steps[1].kind == ActionKind.NAVIGATE_TO_DEST
    assert mutated.methods[0].steps[1].route_url == "/view_cart"
    assert mutated.methods[0].steps[1].ablated is False

    pom_p = tmp_path / "pages" / "cartDestPage.ts"
    spec_p = tmp_path / "tests" / "cartDest.spec.ts"
    emit_test_plan_to_files(mutated, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    assert 'await this.page.goto(new URL("/view_cart", this.page.url()).toString());' in pom_code


def test_v1_2_ir_ablation_preserves_parameterized_signature_and_anchored_crash_allows_app_banner_text(tmp_path):
    """Test 7: Ablating parameterized FILL preserves method signature (zero TS2554); Received: 'TypeError in app banner' stays KILLED."""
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
    from utils.ir_compiler import emit_test_plan_to_files
    from validators.action_ablation import ablate_test_plan_ir, classify_ablation_outcome

    plan = TestPlanIR(
        module_name="param_form",
        pom_class_name="ParamFormPage",
        pom_instance_name="paramFormPage",
        test_title="FR-V12-IR-7: Parameterized fill method signature stays intact when ablated.",
        base_url_fallback="https://example.com/form",
        locators=[
            LocatorChainIR(property_name="noteInput", role="textbox", match_mode=MatchMode.EXACT, value="Note"),
            LocatorChainIR(property_name="savedText", match_mode=MatchMode.TEXT_EXACT, value="Saved"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=["noteVal"],
                steps=[
                    ActionStepIR(
                        kind=ActionKind.FILL,
                        target_property="noteInput",
                        input_param_name="noteVal",
                        default_test_value="hello",
                        action_role=ActionRole.BUSINESS_MUTATION,
                    ),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="https://example.com/form"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow", pom_args=["hello"]),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify Saved",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="savedText",
                ),
            ),
        ],
    )

    mutated, _ = ablate_test_plan_ir(plan, mode="full_workflow")
    assert mutated.methods[0].params == ["noteVal"]
    pom_p = tmp_path / "pages" / "paramFormPage.ts"
    spec_p = tmp_path / "tests" / "paramForm.spec.ts"
    emit_test_plan_to_files(mutated, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    spec_code = spec_p.read_text(encoding="utf-8")
    assert "public async executeWorkflow(noteVal: string): Promise<void>" in pom_code
    assert "// [ABLATED] fill(noteInput)" in pom_code
    assert 'await paramFormPage.executeWorkflow("hello");' in spec_code

    # Mandatory Fix 3: Assertion diff mentioning "TypeError in app banner" inside Received: must STILL classify as KILLED
    banner_fail = (
        "Error: expect(locator).toContainText(expected) failed\n"
        "Expected string: \"Success\"\n"
        "Received string: \"TypeError in app banner\"\n"
    )
    verdict, coupled = classify_ablation_outcome(returncode=1, combined_output=banner_fail)
    assert verdict == "KILLED"
    assert coupled is False
