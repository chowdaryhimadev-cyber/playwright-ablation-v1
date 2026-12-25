"""Site-agnostic unit tests for v3 Grounded Compiler (`utils/v3_grounded_compiler.py`)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from schemas.test_plan_ir import ActionKind, AssertionKind, ValueSourceKind
from utils.v3_grounded_compiler import compile_trace_to_test_plan_ir_v3


def test_two_consecutive_same_named_buttons_stay_distinct_and_never_collapse():
    """Two consecutive clicks on identically named buttons across different cards MUST produce
    TWO distinct actions using Chrome's verified_locators (zero collapse)."""
    trace = {
        "final_url": "https://shop.example.test/cart",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Add to cart"},
                "before_url": "https://shop.example.test/catalog",
                "after_url": "https://shop.example.test/catalog",
                "after_snapshot": '- button "Cart (1)"',
                "after_rendered": {"text": "Alpha Pack added Cart (1)"},
                "verified_locator": {
                    "strategy": "testid",
                    "test_id": "add-alpha-pack",
                    "test_id_attr": "data-test",
                    "role": "button",
                    "name": "Add to cart",
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            },
            {
                "sequence": 1,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Add to cart"},
                "before_url": "https://shop.example.test/catalog",
                "after_url": "https://shop.example.test/catalog",
                "after_snapshot": '- button "Cart (2)"\n- text: Alpha Pack\n- text: Beta Pack',
                "after_rendered": {"text": "Alpha Pack Beta Pack Cart (2)"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "button",
                    "name": "Add to cart",
                    "exact": True,
                    "container": {
                        "strategy": "locator_has_text",
                        "test_id": "catalog-card",
                        "test_id_attr": "data-test",
                        "has_text": "Beta Pack",
                    },
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            },
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "addAlphaButton", "1": "addBetaButton"},
            "checkpoints": [
                {
                    "after_step": 1,
                    "description": "Verify cart shows 2 items",
                    "kind": "to_be_visible",
                    "locator": {"strategy": "text", "value": "Cart (2)"},
                    "expected_value": "Cart (2)",
                }
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="catalog",
        class_name="CatalogPage",
        test_title="Add Alpha Pack and Beta Pack to cart",
        compact_trace=trace,
        base_url="https://shop.example.test/catalog",
        llm_caller=fake_llm,
    )
    click_steps = [st for m in plan.methods for st in m.steps if st.kind == ActionKind.CLICK]
    assert len(click_steps) == 2
    assert click_steps[0].target_property == "addAlphaButton"
    assert click_steps[1].target_property == "addBetaButton"
    loc_map = {l.property_name: l for l in plan.locators}
    assert loc_map["addAlphaButton"].value == "add-alpha-pack"
    assert loc_map["addAlphaButton"].test_id_attr == "data-test"
    assert loc_map["addBetaButton"].container is not None
    assert loc_map["addBetaButton"].container.has_text == "Beta Pack"


def test_hallucinated_and_empty_assertions_strictly_rejected():
    """Hallucinated DOM text and empty text assertions from LLM are strictly dropped."""
    trace = {
        "final_url": "https://app.example.test/done",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Finish"},
                "before_url": "https://app.example.test/review",
                "after_url": "https://app.example.test/done",
                "after_snapshot": '- heading "Order Confirmed"',
                "after_rendered": {"text": "Order Confirmed"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "button",
                    "name": "Finish",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            }
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "finishButton"},
            "checkpoints": [
                {
                    "after_step": 0,
                    "description": "Hallucinated text not in DOM",
                    "kind": "to_be_visible",
                    "locator": {"strategy": "text", "value": "Invented Phantom Banner"},
                    "expected_value": "Invented Phantom Banner",
                },
                {
                    "after_step": 0,
                    "description": "Empty text assertion",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Order Confirmed"},
                    "expected_value": "",
                },
                {
                    "after_step": 0,
                    "description": "Real confirmation heading",
                    "kind": "to_be_visible",
                    "locator": {"strategy": "role", "role": "heading", "name": "Order Confirmed", "exact": True},
                    "expected_value": "Order Confirmed",
                },
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="checkout",
        class_name="CheckoutPage",
        test_title="Click Finish and verify Order Confirmed",
        compact_trace=trace,
        base_url="https://app.example.test/review",
        llm_caller=fake_llm,
    )
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert len(asserts) == 1
    assert asserts[0].description == "Real confirmation heading"


def test_mid_flow_checkpoints_and_negative_password_compile_through_ts_emitter_and_ast(tmp_path):
    """Mid-flow checkpoints split cleanly into executeStep1/executeStep2, negative password
    stays literal (not TEST_PASSWORD) without visible-text assertion, valid password uses
    TEST_PASSWORD, and emitted TS passes both ts_emitter.js and ast_validator.js."""
    repo_root = Path(__file__).resolve().parent.parent
    trace = {
        "final_url": "https://auth.example.test/dashboard",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "type", "text": "demo_user", "credential_env": "TEST_USERNAME"},
                "target": {"role": "textbox", "name": "Username"},
                "before_url": "https://auth.example.test/login",
                "after_url": "https://auth.example.test/login",
                "after_snapshot": '- textbox "Username": demo_user',
                "after_rendered": {"text": "Login"},
                "verified_locator": {"strategy": "role", "role": "textbox", "name": "Username", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
            {
                "sequence": 1,
                "action": {"action": "type", "text": "bad_pw_999"},
                "target": {"role": "textbox", "name": "Password"},
                "before_url": "https://auth.example.test/login",
                "after_url": "https://auth.example.test/login",
                "after_snapshot": '- textbox "Password": bad_pw_999',
                "after_rendered": {"text": "Login"},
                "verified_locator": {"strategy": "role", "role": "textbox", "name": "Password", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
            {
                "sequence": 2,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Login"},
                "before_url": "https://auth.example.test/login",
                "after_url": "https://auth.example.test/login",
                "after_snapshot": '- alert: Credentials do not match',
                "after_rendered": {"text": "Credentials do not match"},
                "verified_locator": {"strategy": "role", "role": "button", "name": "Login", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
            {
                "sequence": 3,
                "action": {"action": "type", "text": "${ENV:TEST_PASSWORD}", "credential_env": "TEST_PASSWORD"},
                "target": {"role": "textbox", "name": "Password"},
                "before_url": "https://auth.example.test/login",
                "after_url": "https://auth.example.test/login",
                "after_snapshot": '- textbox "Password"',
                "after_rendered": {"text": "Login"},
                "verified_locator": {"strategy": "role", "role": "textbox", "name": "Password", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
            {
                "sequence": 4,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Login"},
                "before_url": "https://auth.example.test/login",
                "after_url": "https://auth.example.test/dashboard",
                "after_snapshot": '- heading "Welcome Home"',
                "after_rendered": {"text": "Welcome Home"},
                "verified_locator": {"strategy": "role", "role": "button", "name": "Login", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "usernameInput", "1": "passwordInput", "2": "loginButton"},
            "checkpoints": [
                {
                    "after_step": 1,
                    "description": "Should be rejected: masked/overwritten password",
                    "kind": "to_be_visible",
                    "locator": {"strategy": "text", "value": "bad_pw_999"},
                    "expected_value": "bad_pw_999",
                },
                {
                    "after_step": 2,
                    "description": "Verify invalid credentials error is displayed",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Credentials do not match"},
                    "expected_value": "Credentials do not match",
                },
                {
                    "after_step": 4,
                    "description": "Verify Welcome Home heading is visible",
                    "kind": "to_be_visible",
                    "locator": {"strategy": "role", "role": "heading", "name": "Welcome Home", "exact": True},
                    "expected_value": "Welcome Home",
                },
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="auth_flow",
        class_name="AuthFlowPage",
        test_title="Attempt login with bad_pw_999, verify error, then recover and verify Welcome Home",
        compact_trace=trace,
        base_url="https://auth.example.test/login",
        llm_caller=fake_llm,
    )
    assert [m.method_name for m in plan.methods] == ["executeStep1", "executeStep2"]
    all_steps = [st for m in plan.methods for st in m.steps]
    pw_steps = [st for st in all_steps if st.target_property == "passwordInput"]
    assert len(pw_steps) == 2
    assert pw_steps[0].value_source == ValueSourceKind.LITERAL and pw_steps[0].secret_env_var is None
    assert pw_steps[1].value_source == ValueSourceKind.SECRET_ENV and pw_steps[1].secret_env_var == "TEST_PASSWORD"

    # Emit TS under repo_root so tsconfig.json rootDir & @playwright/test resolve cleanly
    import os
    import shutil
    stage_root = repo_root / "qa-artifacts" / "_tmp_v3_ast_test"
    try:
        out_root = stage_root / "output"
        pom_out = out_root / "pages" / "auth_flowPage.ts"
        spec_out = out_root / "tests" / "auth_flow.spec.ts"
        ir_path = stage_root / "auth_flow.ir.json"
        pom_out.parent.mkdir(parents=True, exist_ok=True)
        spec_out.parent.mkdir(parents=True, exist_ok=True)
        ir_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        for base_name in ("BasePage.ts", "BaseComponent.ts"):
            (pom_out.parent / base_name).write_text(
                (repo_root / "output" / "pages" / base_name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )

        res_emit = subprocess.run(
            ["node", str(repo_root / "validators" / "ts_emitter.js"), str(ir_path), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), timeout=30,
        )
        assert res_emit.returncode == 0, f"ts_emitter failed: {res_emit.stderr}\n{res_emit.stdout}"
        pom_code = pom_out.read_text(encoding="utf-8")
        spec_code = spec_out.read_text(encoding="utf-8")
        assert 'process.env.TEST_INVALID_PASSWORD || "bad_pw_999"' in pom_code
        assert 'process.env.TEST_PASSWORD || ""' in pom_code
        assert all("bad_pw_999" not in ln for ln in spec_code.splitlines() if "expect(" in ln)
        assert "executeStep1()" in spec_code and "executeStep2()" in spec_code

        full_env = os.environ.copy()
        full_env["QA_WORKSPACE_OUTPUT"] = str(out_root)
        res_ast = subprocess.run(
            ["node", str(repo_root / "validators" / "ast_validator.js"), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), env=full_env, timeout=30,
        )
        assert res_ast.returncode == 0, f"ast_validator failed: {res_ast.stdout}\n{res_ast.stderr}"
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def test_trace_synthesis_preserves_verified_locator_on_trace_step():
    """trace_synthesis + TraceStep must accept and preserve verified_locator without extra_forbidden."""
    from schemas.test_plan_ir import TraceStep
    from utils.trace_synthesis import compact_workflow_trace

    vl = {
        "strategy": "testid",
        "test_id": "add-item-1",
        "test_id_attr": "data-test",
        "role": "button",
        "name": "Add to cart",
        "live_match_count": 1,
        "verified_in_dom": True,
    }
    obs = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": {
                    "action": "click",
                    "observation_mode": "interactive",
                    "evaluation_previous_goal": "success",
                    "memory": "m",
                    "goal_achieved": True,
                    "target_id": 1,
                    "intent_quote": "Add item",
                    "reason": "Add item",
                    "outcome_ids": ["O1"],
                },
                "target": {"role": "button", "name": "Add to cart", "ref": "e1"},
                "before_snapshot": '- button "Add to cart" [ref=e1]',
                "after_snapshot": '- button "Remove" [ref=e2]',
                "before_url": "https://shop.example.test/items",
                "after_url": "https://shop.example.test/items",
                "observed_at": "2026-12-24T00:00:00+00:00",
                "verified_locator": vl,
            }
        ],
    }
    compact = compact_workflow_trace(obs)
    assert compact["actions"][0]["verified_locator"] == vl
    step_model = TraceStep.model_validate(compact["actions"][0])
    assert step_model.verified_locator == vl


def test_v3_compiler_preserves_dom_assertions_with_raw_observations_and_compacted_trace():
    """Passing raw_observations alongside compact_trace must preserve all grounded DOM
    assertions (toBeVisible, toContainText, not_to_be_visible, currency regex) without
    dropping them to toHaveURL-only."""
    from utils.trace_synthesis import compact_workflow_trace

    raw_obs = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": {
                    "action": "click", "observation_mode": "interactive",
                    "evaluation_previous_goal": "success", "memory": "m",
                    "goal_achieved": False, "target_id": 1,
                    "intent_quote": "Add item and check price", "reason": "Add", "outcome_ids": ["O1"],
                },
                "target": {"role": "button", "name": "Add", "ref": "e1"},
                "before_snapshot": '- button "Add" [ref=e1]',
                "after_snapshot": '- cell "Nadia"\n- text: $45.17\n- text: Draft Item',
                "after_rendered": json.dumps({"text": "Nadia $45.17 Draft Item"}),
                "before_url": "https://app.example.test/items",
                "after_url": "https://app.example.test/items",
                "observed_at": "2026-12-24T00:00:00+00:00",
                "verified_locator": {"strategy": "role", "role": "button", "name": "Add", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
            {
                "sequence": 1,
                "action": {
                    "action": "click", "observation_mode": "interactive",
                    "evaluation_previous_goal": "success", "memory": "m",
                    "goal_achieved": True, "target_id": 2,
                    "intent_quote": "Remove draft", "reason": "Remove", "outcome_ids": ["O1"],
                },
                "target": {"role": "button", "name": "Clear draft", "ref": "e2"},
                "before_snapshot": '- button "Clear draft" [ref=e2]\n- cell "Nadia"\n- text: $45.17\n- text: Draft Item',
                "after_snapshot": '- cell "Nadia"\n- text: $45.17\n- text: In stock',
                "after_rendered": json.dumps({"text": "Nadia $45.17 In stock"}),
                "before_url": "https://app.example.test/items",
                "after_url": "https://app.example.test/items",
                "observed_at": "2026-12-24T00:00:01+00:00",
                "verified_locator": {"strategy": "role", "role": "button", "name": "Clear draft", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
        ],
    }
    compact = compact_workflow_trace(raw_obs)

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "addButton", "1": "clearDraftButton"},
            "checkpoints": [
                {"after_step": 1, "description": "Verify Nadia visible", "kind": "to_be_visible", "locator": {"strategy": "text", "value": "Nadia"}, "expected_value": "Nadia"},
                {"after_step": 1, "description": "Verify price format", "kind": "to_contain_text", "locator": {"strategy": "text", "value": "$45.17"}, "expected_value": "$45.17"},
                {"after_step": 1, "description": "Verify In stock", "kind": "to_contain_text", "locator": {"strategy": "text", "value": "In stock"}, "expected_value": "In stock"},
                {"after_step": 1, "description": "Verify Draft Item removed", "kind": "not_to_be_visible", "locator": {"strategy": "text", "value": "Draft Item"}, "expected_value": "Draft Item"},
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="items",
        class_name="ItemsPage",
        test_title="Add item, clear draft, verify Nadia, price, In stock, and Draft Item gone",
        compact_trace=compact,
        raw_observations=raw_obs,
        base_url="https://app.example.test/items",
        llm_caller=fake_llm,
    )
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert len(asserts) == 4, f"Expected all 4 DOM assertions preserved, got {[a.description for a in asserts]}"
    assert any(a.kind == AssertionKind.NOT_TO_BE_VISIBLE for a in asserts)
    assert any(a.expected_regex_pattern and r"\d" in a.expected_regex_pattern for a in asserts)


def test_v3_validator_rejects_multi_cell_concat_regex_and_binds_select_to_have_value():
    """1) Multi-cell concatenated getByText regexes spanning separate table cells are rejected
       while individual cell assertions pass.
    2) Combobox select_option actions bind cleanly to .toHaveValue(...) on the verified combobox."""
    trace = {
        "final_url": "https://app.example.test/table",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "select", "option_value": "Price (low to high)"},
                "target": {"role": "combobox", "name": "Sort order", "ref": "c1"},
                "before_url": "https://app.example.test/table",
                "after_url": "https://app.example.test/table",
                "after_snapshot": '- combobox "Sort order"\n- cell "Nadia"\n- cell "Patel"\n- cell "29"\n- cell "Platform"',
                "after_rendered": {"text": "Nadia Patel 29 Platform"},
                "after_control_states": [
                    {"role": "combobox", "accessible_name": "Sort order", "dom_value": "price_asc", "visible": True}
                ],
                "verified_locator": {
                    "strategy": "role",
                    "role": "combobox",
                    "name": "Sort order",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            }
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "sortOrderDropdown"},
            "checkpoints": [
                {
                    "after_step": 0,
                    "description": "Bad multi-cell concatenated regex",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": None},
                    "expected_value": None,
                    "expected_regex_pattern": r"Nadia\s+Patel\s+29\s+Platform",
                },
                {
                    "after_step": 0,
                    "description": "Good individual cell check",
                    "kind": "to_be_visible",
                    "locator": {"strategy": "role", "role": "cell", "name": "Nadia", "exact": True},
                    "expected_value": "Nadia",
                },
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="records",
        class_name="RecordsPage",
        test_title="Sort by Price (low to high) and verify Nadia in table",
        compact_trace=trace,
        base_url="https://app.example.test/table",
        llm_caller=fake_llm,
    )
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert not any(a.expected_regex_pattern and "Patel" in a.expected_regex_pattern for a in asserts)
    assert any(a.kind == AssertionKind.TO_BE_VISIBLE and a.expected_value == "Nadia" for a in asserts)
    sel_asserts = [a for a in asserts if a.kind == AssertionKind.TO_HAVE_VALUE]
    assert len(sel_asserts) == 1
    assert sel_asserts[0].target_property == "sortOrderDropdown"
    assert sel_asserts[0].expected_value == "price_asc"


def test_v3_security_guard_drops_to_have_value_on_password_input():
    """Never emit literal `.toHaveValue(...)` assertions on masked/password inputs."""
    trace = {
        "final_url": "https://auth.example.test/home",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "type", "text": "${ENV:TEST_PASSWORD}", "credential_env": "TEST_PASSWORD"},
                "target": {"role": "textbox", "name": "Password"},
                "before_url": "https://auth.example.test/login",
                "after_url": "https://auth.example.test/login",
                "after_snapshot": '- textbox "Password": top_secret_val',
                "after_rendered": {"text": "Login"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "textbox",
                    "name": "Password",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            },
            {
                "sequence": 1,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Sign In"},
                "before_url": "https://auth.example.test/login",
                "after_url": "https://auth.example.test/home",
                "after_snapshot": '- heading "Dashboard"',
                "after_rendered": {"text": "Dashboard"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "button",
                    "name": "Sign In",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            },
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "passwordInput", "1": "signInButton"},
            "checkpoints": [
                {
                    "after_step": 0,
                    "description": "Password field retains secret",
                    "kind": "to_have_value",
                    "locator": {"strategy": "role", "role": "textbox", "name": "Password", "exact": True},
                    "expected_value": "top_secret_val",
                },
                {
                    "after_step": 1,
                    "description": "Dashboard heading visible",
                    "kind": "to_be_visible",
                    "locator": {"strategy": "role", "role": "heading", "name": "Dashboard", "exact": True},
                    "expected_value": "Dashboard",
                },
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="auth_guard",
        class_name="AuthGuardPage",
        test_title="Log in and verify Dashboard",
        compact_trace=trace,
        base_url="https://auth.example.test/login",
        llm_caller=fake_llm,
    )
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert not any(a.kind == AssertionKind.TO_HAVE_VALUE for a in asserts), f"Password toHaveValue leaked: {asserts}"
    assert any(a.kind == AssertionKind.TO_BE_VISIBLE and a.expected_value == "Dashboard" for a in asserts)


def test_v3_requirement_coverage_gate_repairs_or_fails_closed():
    """Requirement Coverage Gate:
    1) When initial LLM pass omits an explicit verification clause that has DOM evidence,
       a single targeted repair call runs and recovers it.
    2) When even the repair call fails to cover the clause, the compiler fails closed
       with REQUIREMENT_COVERAGE_GAP (never silently passes)."""
    trace = {
        "final_url": "https://app.example.test/account",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Deposit"},
                "before_url": "https://app.example.test/account",
                "after_url": "https://app.example.test/account",
                "after_snapshot": '- text: Deposit Successful\n- text: Balance: 500',
                "after_rendered": {"text": "Deposit Successful Balance: 500"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "button",
                    "name": "Deposit",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            }
        ],
    }

    calls = {"n": 0}

    def repair_llm(_prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return json.dumps({
                "property_names": {"0": "depositButton"},
                "checkpoints": [
                    {
                        "after_step": 0,
                        "description": "Verify Deposit Successful",
                        "kind": "to_contain_text",
                        "locator": {"strategy": "text", "value": "Deposit Successful"},
                        "expected_value": "Deposit Successful",
                    }
                ],
            })
        return json.dumps({
            "checkpoints": [
                {
                    "after_step": 0,
                    "description": "Verify Balance: 500",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Balance: 500"},
                    "expected_value": "Balance: 500",
                }
            ]
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="account_deposit",
        class_name="AccountDepositPage",
        test_title="Click Deposit and verify 'Deposit Successful' and verify 'Balance: 500' is displayed",
        compact_trace=trace,
        base_url="https://app.example.test/account",
        llm_caller=repair_llm,
    )
    assert calls["n"] == 2
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert any("Deposit Successful" in (a.expected_value or "") for a in asserts)
    assert any("500" in (a.expected_value or "") for a in asserts)

    def stubborn_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "depositButton"},
            "checkpoints": [
                {
                    "after_step": 0,
                    "description": "Verify Deposit Successful",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Deposit Successful"},
                    "expected_value": "Deposit Successful",
                }
            ],
        })

    import pytest
    from schemas.test_plan_ir import IRCompilationError
    with pytest.raises(IRCompilationError, match="REQUIREMENT_COVERAGE_GAP"):
        compile_trace_to_test_plan_ir_v3(
            module_name="account_deposit_gap",
            class_name="AccountDepositGapPage",
            test_title="Click Deposit and verify 'Deposit Successful' and verify 'Balance: 500' is displayed",
            compact_trace=trace,
            base_url="https://app.example.test/account",
            llm_caller=stubborn_llm,
        )


def test_v3_handle_dialog_emits_page_once_before_trigger_and_passes_ast():
    """Native browser dialog steps compile as ActionKind.HANDLE_DIALOG armed immediately
    before the triggering click, with zero URL locators and 0 AST violations."""
    import os
    import shutil
    from schemas.test_plan_ir import ActionKind

    trace = {
        "final_url": "https://app.example.test/order",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Submit Order"},
                "before_url": "https://app.example.test/order",
                "after_url": "https://app.example.test/order",
                "after_snapshot": '- text: Order submitted',
                "after_rendered": {"text": "Order submitted"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "button",
                    "name": "Submit Order",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            },
            {
                "sequence": 1,
                "action": {"action": "handle_dialog", "accept": True},
                "target": {"role": "dialog", "name": "https://app.example.test/order"},
                "before_url": "https://app.example.test/order",
                "after_url": "https://app.example.test/order",
                "after_snapshot": '- text: Order submitted',
                "after_rendered": {"text": "Order submitted"},
            },
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "submitOrderButton"},
            "checkpoints": [
                {
                    "after_step": 1,
                    "description": "Verify Order submitted",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Order submitted"},
                    "expected_value": "Order submitted",
                }
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="order_dialog",
        class_name="OrderDialogPage",
        test_title="Submit Order, accept dialog, and verify 'Order submitted'",
        compact_trace=trace,
        base_url="https://app.example.test/order",
        llm_caller=fake_llm,
    )
    steps = [st for m in plan.methods for st in m.steps]
    assert len(steps) == 2
    assert steps[0].kind == ActionKind.HANDLE_DIALOG
    assert steps[1].kind == ActionKind.CLICK
    assert not any("https://" in (loc.value or "") for loc in plan.locators)

    repo_root = Path(__file__).resolve().parents[1]
    stage_root = repo_root / "qa-artifacts" / "_tmp_v3_dialog_test"
    try:
        out_root = stage_root / "output"
        pom_out = out_root / "pages" / "order_dialogPage.ts"
        spec_out = out_root / "tests" / "order_dialog.spec.ts"
        ir_path = stage_root / "order_dialog.ir.json"
        pom_out.parent.mkdir(parents=True, exist_ok=True)
        spec_out.parent.mkdir(parents=True, exist_ok=True)
        ir_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        for base_name in ("BasePage.ts", "BaseComponent.ts"):
            (pom_out.parent / base_name).write_text(
                (repo_root / "output" / "pages" / base_name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )

        res_emit = subprocess.run(
            ["node", str(repo_root / "validators" / "ts_emitter.js"), str(ir_path), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), timeout=30,
        )
        assert res_emit.returncode == 0, f"ts_emitter failed: {res_emit.stderr}\n{res_emit.stdout}"
        pom_code = pom_out.read_text(encoding="utf-8")
        assert "this.page.once('dialog'" in pom_code
        assert pom_code.index("this.page.once('dialog'") < pom_code.index("submitOrderButton.click(")

        full_env = os.environ.copy()
        full_env["QA_WORKSPACE_OUTPUT"] = str(out_root)
        res_ast = subprocess.run(
            ["node", str(repo_root / "validators" / "ast_validator.js"), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), env=full_env, timeout=30,
        )
        assert res_ast.returncode == 0, f"ast_validator failed: {res_ast.stdout}\n{res_ast.stderr}"
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def test_v3_html_matcher_law_converts_textarea_contain_text_to_have_value():
    """Planned `to_contain_text` on a `<textarea>` / `textbox` is deterministically converted
    to `to_have_value` (never emitted as `toContainText` on a form text control)."""
    trace = {
        "final_url": "https://app.example.test/form",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "type", "text": "Sample note"},
                "target": {"role": "textbox", "name": "Notes"},
                "before_url": "https://app.example.test/form",
                "after_url": "https://app.example.test/form",
                "after_snapshot": '- textbox "Notes": Sample note',
                "after_rendered": {"text": "Notes"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "textbox",
                    "name": "Notes",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
                "verified_assertion_anchors": [
                    {
                        "verified_locator": {
                            "strategy": "role",
                            "role": "textbox",
                            "name": "Notes",
                            "exact": True,
                            "live_match_count": 1,
                            "verified_in_dom": True,
                        },
                        "observed_text": "",
                        "observed_value": "Sample note",
                        "observed_checked": None,
                        "tag_name": "textarea",
                        "role": "textbox",
                        "is_form_control": True,
                        "is_password": False,
                        "live_match_count": 1,
                    }
                ],
            }
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "notesTextarea"},
            "checkpoints": [
                {
                    "after_step": 0,
                    "anchor_index": 0,
                    "description": "Verify Notes textarea holds Sample note",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "role", "role": "textbox", "name": "Notes", "exact": True},
                    "expected_value": "Sample note",
                }
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="notes_form",
        class_name="NotesFormPage",
        test_title="Enter Sample note in Notes",
        compact_trace=trace,
        base_url="https://app.example.test/form",
        llm_caller=fake_llm,
    )
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert len(asserts) == 1
    assert asserts[0].kind == AssertionKind.TO_HAVE_VALUE
    assert asserts[0].expected_value == "Sample note"


def test_v3_node_text_grounding_rejects_mismatched_anchor_and_binds_verified_anchor():
    """1) A planned regex `/Notice.*accepted/i` bound to an anchor whose Chrome-observed text is
       'Trigger notice' is strictly REJECTED by deterministic node-text grounding.
    2) Binding to the real `<p id='result'>` anchor (`Notice was accepted`) succeeds with a
       Chrome-verified locator and ZERO `:not(...)` exclusions."""
    trace = {
        "final_url": "https://app.example.test/notice",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Trigger notice"},
                "before_url": "https://app.example.test/notice",
                "after_url": "https://app.example.test/notice",
                "after_snapshot": '- button "Trigger notice"\n- text: Notice was accepted',
                "after_rendered": {"text": "Trigger notice Notice was accepted"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "button",
                    "name": "Trigger notice",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
                "verified_assertion_anchors": [
                    {
                        "verified_locator": {
                            "strategy": "text",
                            "text": "Trigger notice",
                            "exact": True,
                            "live_match_count": 1,
                            "verified_in_dom": True,
                        },
                        "observed_text": "Trigger notice",
                        "observed_value": None,
                        "observed_checked": None,
                        "tag_name": "span",
                        "role": None,
                        "is_form_control": False,
                        "is_password": False,
                        "live_match_count": 1,
                    },
                    {
                        "verified_locator": {
                            "strategy": "form_attr",
                            "attr_selector": "#result",
                            "exact": False,
                            "live_match_count": 1,
                            "verified_in_dom": True,
                        },
                        "observed_text": "Notice was accepted",
                        "observed_value": None,
                        "observed_checked": None,
                        "tag_name": "p",
                        "role": None,
                        "is_form_control": False,
                        "is_password": False,
                        "live_match_count": 1,
                    },
                ],
            }
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "triggerNoticeButton"},
            "checkpoints": [
                {
                    "after_step": 0,
                    "anchor_index": 0,
                    "description": "Bad assertion pointing at Trigger notice",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Trigger notice"},
                    "expected_regex_pattern": r"Notice.*accepted",
                },
                {
                    "after_step": 0,
                    "anchor_index": 1,
                    "description": "Good assertion bound to verified #result paragraph",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Notice was accepted"},
                    "expected_regex_pattern": r"Notice.*accepted",
                },
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="notice_check",
        class_name="NoticeCheckPage",
        test_title="Click Trigger notice and verify Notice was accepted",
        compact_trace=trace,
        base_url="https://app.example.test/notice",
        llm_caller=fake_llm,
    )
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert len(asserts) == 1
    assert asserts[0].description == "Good assertion bound to verified #result paragraph"
    plan_json = plan.model_dump_json()
    assert ":not(" not in plan_json
    assert "#result" in plan_json


def test_v3_structured_acceptance_criteria_unquoted_and_compound_gap():
    """1) Plain-English unquoted goal with 2 requirements decomposes into 2 separate atomic
       `AcceptanceCriterion` objects and catches when 1 is omitted.
    2) Compound 'verify Alpha and Beta' fails closed with `REQUIREMENT_COVERAGE_GAP` when
       only Alpha is asserted."""
    import pytest
    from schemas.test_plan_ir import IRCompilationError
    from utils.v3_grounded_compiler import decompose_acceptance_criteria

    unquoted_goal = "Apply coupon code, then verify the discount applies and an error warning is shown."
    criteria = decompose_acceptance_criteria(unquoted_goal)
    assert len(criteria) == 2, f"Expected 2 atomic criteria for unquoted compound goal, got: {criteria}"
    assert criteria[0].kind == "state_changed"
    assert criteria[1].kind == "validation_error"

    trace = {
        "final_url": "https://app.example.test/checkout",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Apply"},
                "before_url": "https://app.example.test/checkout",
                "after_url": "https://app.example.test/checkout",
                "after_snapshot": '- text: Discount applied\n- text: Warning: limit reached',
                "after_rendered": {"text": "Discount applied Warning: limit reached"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "button",
                    "name": "Apply",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            }
        ],
    }

    def only_first_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "applyButton"},
            "checkpoints": [
                {
                    "after_step": 0,
                    "description": "Verify discount applied",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Discount applied"},
                    "expected_value": "Discount applied",
                }
            ],
        })

    with pytest.raises(IRCompilationError, match="REQUIREMENT_COVERAGE_GAP"):
        compile_trace_to_test_plan_ir_v3(
            module_name="checkout_coupon",
            class_name="CheckoutCouponPage",
            test_title="Apply coupon and verify discount applied and warning is shown",
            compact_trace=trace,
            base_url="https://app.example.test/checkout",
            llm_caller=only_first_llm,
        )


def test_v3_locatorless_reload_go_back_and_unique_entity_suffix_pass_ast():
    """1) RELOAD and GO_BACK emit locator-less `this.page.reload(...)` / `this.page.goBack(...)`
       with 0 DOM locators and 0 AST Rule 8 URL errors.
    2) Creation slug input gets a runtime unique suffix variable (`RuntimeVarIR`) that compiles
       cleanly through `ts_emitter.js` + `ast_validator.js` with 0 errors.
    3) Multi-stage plain-English goal decomposes into >= 3 atomic acceptance criteria."""
    import os
    import shutil
    from schemas.test_plan_ir import ActionKind
    from utils.v3_grounded_compiler import decompose_acceptance_criteria

    multi_goal = (
        "Sign in, create a new workspace named alpha-audit-space, open a new ticket reporting "
        "a calculation error, close that ticket, reload the page, and confirm the ticket remains closed."
    )
    criteria = decompose_acceptance_criteria(multi_goal)
    assert len(criteria) >= 4, f"Expected >= 4 atomic criteria for multi-stage goal, got: {criteria}"

    trace = {
        "final_url": "https://app.example.test/alpha-audit-space/tickets/1",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "type", "text": "alpha-audit-space"},
                "target": {"role": "textbox", "name": "Workspace Name"},
                "before_url": "https://app.example.test/new",
                "after_url": "https://app.example.test/new",
                "after_snapshot": '- textbox "Workspace Name": alpha-audit-space',
                "after_rendered": {"text": "Workspace Name"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "textbox",
                    "name": "Workspace Name",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            },
            {
                "sequence": 1,
                "action": {"action": "reload"},
                "target": {"role": "document", "name": "https://app.example.test/alpha-audit-space/tickets/1"},
                "before_url": "https://app.example.test/alpha-audit-space/tickets/1",
                "after_url": "https://app.example.test/alpha-audit-space/tickets/1",
                "after_snapshot": '- text: Closed',
                "after_rendered": {"text": "Closed"},
            },
            {
                "sequence": 2,
                "action": {"action": "go_back"},
                "target": {"role": "document", "name": "https://app.example.test/alpha-audit-space/tickets"},
                "before_url": "https://app.example.test/alpha-audit-space/tickets/1",
                "after_url": "https://app.example.test/alpha-audit-space/tickets",
                "after_snapshot": '- text: Closed',
                "after_rendered": {"text": "Closed"},
            },
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "workspaceNameInput"},
            "checkpoints": [
                {
                    "after_step": 1,
                    "description": "Verify ticket remains Closed",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "text", "value": "Closed"},
                    "expected_value": "Closed",
                }
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="workspace_lifecycle",
        class_name="WorkspaceLifecyclePage",
        test_title="Create workspace, reload, and confirm Closed",
        compact_trace=trace,
        base_url="https://app.example.test/new",
        llm_caller=fake_llm,
    )
    steps = [st for m in plan.methods for st in m.steps]
    assert any(st.kind == ActionKind.RELOAD and st.target_property == "root" for st in steps)
    assert any(st.kind == ActionKind.GO_BACK and st.target_property == "root" for st in steps)
    assert not any("https://" in (loc.value or "") for loc in plan.locators)
    assert len(plan.runtime_vars) == 1 and plan.runtime_vars[0].prefix == "alpha-audit-space"

    repo_root = Path(__file__).resolve().parents[1]
    stage_root = repo_root / "qa-artifacts" / "_tmp_v3_reload_suffix_test"
    try:
        out_root = stage_root / "output"
        pom_out = out_root / "pages" / "workspace_lifecyclePage.ts"
        spec_out = out_root / "tests" / "workspace_lifecycle.spec.ts"
        ir_path = stage_root / "workspace_lifecycle.ir.json"
        pom_out.parent.mkdir(parents=True, exist_ok=True)
        spec_out.parent.mkdir(parents=True, exist_ok=True)
        ir_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        for base_name in ("BasePage.ts", "BaseComponent.ts"):
            (pom_out.parent / base_name).write_text(
                (repo_root / "output" / "pages" / base_name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        res_emit = subprocess.run(
            ["node", str(repo_root / "validators" / "ts_emitter.js"), str(ir_path), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), timeout=30,
        )
        assert res_emit.returncode == 0, f"ts_emitter failed: {res_emit.stderr}\n{res_emit.stdout}"
        pom_code = pom_out.read_text(encoding="utf-8")
        spec_code = spec_out.read_text(encoding="utf-8")
        assert "this.page.reload({ waitUntil: 'domcontentloaded' })" in pom_code
        assert "this.page.goBack({ waitUntil: 'domcontentloaded' })" in pom_code
        assert "alpha-audit-space-${runId}" in spec_code

        full_env = os.environ.copy()
        full_env["QA_WORKSPACE_OUTPUT"] = str(out_root)
        res_ast = subprocess.run(
            ["node", str(repo_root / "validators" / "ast_validator.js"), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), env=full_env, timeout=30,
        )
        assert res_ast.returncode == 0, f"ast_validator failed: {res_ast.stdout}\n{res_ast.stderr}"
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def test_v3_anchored_root_url_and_ast_rejects_tautology_slash_regex():
    """1) Root path `/` URL assertion compiles to anchored `^https?://[^/]+/?$` (never `/\\//i`),
       which matches `http://127.0.0.1:3099/` and rejects `http://127.0.0.1:3099/login`.
    2) `ast_validator.js` Rule 17 rejects tautology `toHaveURL(/\\//i)`."""
    import os
    import re
    import shutil
    from utils.v3_grounded_compiler import _v3_url_route_regex

    root_rx = _v3_url_route_regex("/")
    assert root_rx == r"^https?://[^/]+/?$"
    assert re.search(root_rx, "http://127.0.0.1:3099/", re.I) is not None
    assert re.search(root_rx, "http://127.0.0.1:3099", re.I) is not None
    assert re.search(root_rx, "http://127.0.0.1:3099/login", re.I) is None

    repo_root = Path(__file__).resolve().parents[1]
    stage_root = repo_root / "qa-artifacts" / "_tmp_v3_tautology_url_test"
    try:
        out_root = stage_root / "output"
        pom_out = out_root / "pages" / "samplePage.ts"
        spec_out = out_root / "tests" / "sample.spec.ts"
        pom_out.parent.mkdir(parents=True, exist_ok=True)
        spec_out.parent.mkdir(parents=True, exist_ok=True)
        for base_name in ("BasePage.ts", "BaseComponent.ts"):
            (pom_out.parent / base_name).write_text(
                (repo_root / "output" / "pages" / base_name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        pom_out.write_text(
            "import { Page } from '@playwright/test';\n"
            "import { BasePage } from './BasePage';\n"
            "export class SamplePage extends BasePage {\n"
            "  constructor(page: Page) { super(page); }\n"
            "}\n",
            encoding="utf-8",
        )
        spec_out.write_text(
            "import { test, expect } from '@playwright/test';\n"
            "test('tautology url', async ({ page }) => {\n"
            "  await page.goto('/');\n"
            "  await expect(page).toHaveURL(/\\//i);\n"
            "});\n",
            encoding="utf-8",
        )
        full_env = os.environ.copy()
        full_env["QA_WORKSPACE_OUTPUT"] = str(out_root)
        res_ast = subprocess.run(
            ["node", str(repo_root / "validators" / "ast_validator.js"), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), env=full_env, timeout=30,
        )
        assert res_ast.returncode != 0, f"Expected AST Rule 17 rejection for toHaveURL(/\\//i), got: {res_ast.stdout}"
        assert "Tautology URL Assertion" in (res_ast.stdout + res_ast.stderr)
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def test_v3_unique_slug_runtime_var_binds_expected_var_name_and_passes_ast():
    """End-to-end compiler test running real unique-slug RuntimeVarIR binding onto an
    AssertionIR (`expected_var_name`, zero Pydantic field errors) through `ts_emitter.js` + `ast_validator.js`."""
    import os
    import shutil

    trace = {
        "final_url": "https://app.example.test/acct/sample-audit-proj",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "type", "text": "sample-audit-proj"},
                "target": {"role": "textbox", "name": "Project Name"},
                "before_url": "https://app.example.test/new",
                "after_url": "https://app.example.test/new",
                "after_snapshot": '- textbox "Project Name": sample-audit-proj',
                "after_rendered": {"text": "Project Name"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "textbox",
                    "name": "Project Name",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
            },
            {
                "sequence": 1,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Create Project"},
                "before_url": "https://app.example.test/new",
                "after_url": "https://app.example.test/acct/sample-audit-proj",
                "after_snapshot": '- heading "sample-audit-proj"',
                "after_rendered": {"text": "sample-audit-proj"},
                "verified_locator": {
                    "strategy": "role",
                    "role": "button",
                    "name": "Create Project",
                    "exact": True,
                    "live_match_count": 1,
                    "verified_in_dom": True,
                },
                "verified_assertion_anchors": [
                    {
                        "verified_locator": {
                            "strategy": "role",
                            "role": "heading",
                            "name": "sample-audit-proj",
                            "exact": True,
                            "live_match_count": 1,
                            "verified_in_dom": True,
                        },
                        "observed_text": "sample-audit-proj",
                        "observed_value": None,
                        "observed_checked": None,
                        "tag_name": "h1",
                        "role": "heading",
                        "is_form_control": False,
                        "is_password": False,
                        "live_match_count": 1,
                    }
                ],
            },
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "projectNameInput", "1": "createProjectButton"},
            "checkpoints": [
                {
                    "after_step": 1,
                    "anchor_index": 0,
                    "description": "Created project heading displays slug",
                    "kind": "to_contain_text",
                    "locator": {"strategy": "role", "role": "heading", "name": "sample-audit-proj", "exact": True},
                    "expected_value": "sample-audit-proj",
                },
                {
                    "after_step": 1,
                    "description": "Navigated to created project URL",
                    "kind": "to_have_url",
                    "locator": {"strategy": "page_url", "value": "/acct/sample-audit-proj"},
                },
            ],
        })

    plan = compile_trace_to_test_plan_ir_v3(
        module_name="project_create",
        class_name="ProjectCreatePage",
        test_title="Create project sample-audit-proj and confirm it is displayed",
        compact_trace=trace,
        base_url="https://app.example.test/new",
        llm_caller=fake_llm,
    )
    assert len(plan.runtime_vars) == 1
    var_nm = plan.runtime_vars[0].var_name
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert any(a.expected_var_name == var_nm for a in asserts), f"Expected expected_var_name={var_nm}, got {asserts}"

    repo_root = Path(__file__).resolve().parents[1]
    stage_root = repo_root / "qa-artifacts" / "_tmp_v3_expected_var_name_test"
    try:
        out_root = stage_root / "output"
        pom_out = out_root / "pages" / "project_createPage.ts"
        spec_out = out_root / "tests" / "project_create.spec.ts"
        ir_path = stage_root / "project_create.ir.json"
        pom_out.parent.mkdir(parents=True, exist_ok=True)
        spec_out.parent.mkdir(parents=True, exist_ok=True)
        ir_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        for base_name in ("BasePage.ts", "BaseComponent.ts"):
            (pom_out.parent / base_name).write_text(
                (repo_root / "output" / "pages" / base_name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        res_emit = subprocess.run(
            ["node", str(repo_root / "validators" / "ts_emitter.js"), str(ir_path), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), timeout=30,
        )
        assert res_emit.returncode == 0, f"ts_emitter failed: {res_emit.stderr}\n{res_emit.stdout}"
        spec_code = spec_out.read_text(encoding="utf-8")
        assert f"toContainText({var_nm})" in spec_code

        full_env = os.environ.copy()
        full_env["QA_WORKSPACE_OUTPUT"] = str(out_root)
        res_ast = subprocess.run(
            ["node", str(repo_root / "validators" / "ast_validator.js"), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), env=full_env, timeout=30,
        )
        assert res_ast.returncode == 0, f"ast_validator failed: {res_ast.stdout}\n{res_ast.stderr}"
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def test_v3_auth_error_and_dashboard_upgrade_to_contain_text_passing_auditor_policy():
    """Login-error + authenticated-dashboard trace with live Chrome anchors upgrades bare
    `to_be_visible` to value-checking `to_contain_text` and passes BOTH `ast_validator.js`
    and `utils.assertion_policy.validate_spec_assertion_policy` with zero identity errors."""
    import os
    import shutil
    from utils.assertion_policy import inspect_outcome_assertion_coverage

    trace = {
        "final_url": "https://app.example.test/",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "type", "text": "${ENV:TEST_USERNAME}", "credential_env": "TEST_USERNAME"},
                "target": {"role": "textbox", "name": "Username"},
                "before_url": "https://app.example.test/signin",
                "after_url": "https://app.example.test/signin",
                "after_snapshot": '- textbox "Username"',
                "after_rendered": {"text": "Username"},
                "verified_locator": {"strategy": "role", "role": "textbox", "name": "Username", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
            {
                "sequence": 1,
                "action": {"action": "type", "text": "wrong_pw_001"},
                "target": {"role": "textbox", "name": "Password"},
                "before_url": "https://app.example.test/signin",
                "after_url": "https://app.example.test/signin",
                "after_snapshot": '- textbox "Password"',
                "after_rendered": {"text": "Password"},
                "verified_locator": {"strategy": "role", "role": "textbox", "name": "Password", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
            {
                "sequence": 2,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Sign In"},
                "before_url": "https://app.example.test/signin",
                "after_url": "https://app.example.test/signin",
                "after_snapshot": '- alert "Invalid credentials."',
                "after_rendered": {"text": "Invalid credentials."},
                "verified_locator": {"strategy": "role", "role": "button", "name": "Sign In", "exact": True, "live_match_count": 1, "verified_in_dom": True},
                "verified_assertion_anchors": [
                    {
                        "verified_locator": {"strategy": "text", "text": "Invalid credentials.", "exact": True, "live_match_count": 1, "verified_in_dom": True},
                        "observed_text": "Invalid credentials.",
                        "observed_value": None,
                        "observed_checked": None,
                        "tag_name": "div",
                        "role": "alert",
                        "is_form_control": False,
                        "is_password": False,
                        "live_match_count": 1,
                    }
                ],
            },
            {
                "sequence": 3,
                "action": {"action": "type", "text": "${ENV:TEST_PASSWORD}", "credential_env": "TEST_PASSWORD"},
                "target": {"role": "textbox", "name": "Password"},
                "before_url": "https://app.example.test/signin",
                "after_url": "https://app.example.test/signin",
                "after_snapshot": '- textbox "Password"',
                "after_rendered": {"text": "Password"},
                "verified_locator": {"strategy": "role", "role": "textbox", "name": "Password", "exact": True, "live_match_count": 1, "verified_in_dom": True},
            },
            {
                "sequence": 4,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Sign In"},
                "before_url": "https://app.example.test/signin",
                "after_url": "https://app.example.test/",
                "after_snapshot": '- heading "Workspace Overview"',
                "after_rendered": {"text": "Workspace Overview"},
                "verified_locator": {"strategy": "role", "role": "button", "name": "Sign In", "exact": True, "live_match_count": 1, "verified_in_dom": True},
                "verified_assertion_anchors": [
                    {
                        "verified_locator": {"strategy": "role", "role": "heading", "name": "Workspace Overview", "exact": True, "live_match_count": 1, "verified_in_dom": True},
                        "observed_text": "Workspace Overview",
                        "observed_value": None,
                        "observed_checked": None,
                        "tag_name": "h2",
                        "role": "heading",
                        "is_form_control": False,
                        "is_password": False,
                        "live_match_count": 1,
                    }
                ],
            },
        ],
    }

    def fake_llm(_prompt: str) -> str:
        return json.dumps({
            "property_names": {"0": "usernameInput", "1": "passwordInput", "2": "signInButton", "3": "passwordInput", "4": "signInButton"},
            "checkpoints": [
                {"after_step": 2, "anchor_index": 0, "description": "Auth error visible", "kind": "to_be_visible", "locator": {"strategy": "text", "value": "Invalid credentials."}},
                {"after_step": 4, "anchor_index": 0, "description": "Dashboard heading visible", "kind": "to_be_visible", "locator": {"strategy": "role", "role": "heading", "name": "Workspace Overview", "exact": True}},
                {"after_step": 4, "description": "Root dashboard URL", "kind": "to_have_url", "locator": {"strategy": "page_url", "value": "/"}},
            ],
        })

    goal = "Attempt to sign in as demo_user with an invalid password, confirm an authentication error is displayed, then sign in with the valid password and confirm the user dashboard loads."
    plan = compile_trace_to_test_plan_ir_v3(
        module_name="auth_recovery",
        class_name="AuthRecoveryPage",
        test_title=goal,
        compact_trace=trace,
        base_url="https://app.example.test/signin",
        llm_caller=fake_llm,
    )
    asserts = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    assert sum(1 for a in asserts if a.kind == AssertionKind.TO_CONTAIN_TEXT) == 2

    repo_root = Path(__file__).resolve().parents[1]
    stage_root = repo_root / "qa-artifacts" / "_tmp_v3_auditor_policy_test"
    try:
        out_root = stage_root / "output"
        pom_out = out_root / "pages" / "auth_recoveryPage.ts"
        spec_out = out_root / "tests" / "auth_recovery.spec.ts"
        ir_path = stage_root / "auth_recovery.ir.json"
        pom_out.parent.mkdir(parents=True, exist_ok=True)
        spec_out.parent.mkdir(parents=True, exist_ok=True)
        ir_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        for base_name in ("BasePage.ts", "BaseComponent.ts"):
            (pom_out.parent / base_name).write_text(
                (repo_root / "output" / "pages" / base_name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        res_emit = subprocess.run(
            ["node", str(repo_root / "validators" / "ts_emitter.js"), str(ir_path), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), timeout=30,
        )
        assert res_emit.returncode == 0, f"ts_emitter failed: {res_emit.stderr}\n{res_emit.stdout}"
        spec_code = spec_out.read_text(encoding="utf-8")
        assert 'toContainText("Invalid credentials.")' in spec_code
        assert 'toContainText("Workspace Overview")' in spec_code

        full_env = os.environ.copy()
        full_env["QA_WORKSPACE_OUTPUT"] = str(out_root)
        res_ast = subprocess.run(
            ["node", str(repo_root / "validators" / "ast_validator.js"), str(pom_out), str(spec_out)],
            capture_output=True, text=True, cwd=str(repo_root), env=full_env, timeout=30,
        )
        assert res_ast.returncode == 0, f"ast_validator failed: {res_ast.stdout}\n{res_ast.stderr}"

        spec_lines = spec_code.splitlines()
        manifest_assertions = []
        for idx, ln in enumerate(spec_lines, start=1):
            if "await expect(" in ln and ".toContainText(" in ln:
                manifest_assertions.append({
                    "meaningful": True,
                    "awaited": True,
                    "provenance": "EXPLICIT_INTENT",
                    "matcher": "toContainText",
                    "start": {"line": idx},
                    "end": {"line": idx},
                })
        policy = inspect_outcome_assertion_coverage(
            spec_code,
            outcomes=[{"outcome_id": "O1", "requested": goal}],
            manifest={"tests": [{"assertions": manifest_assertions}]},
            ablation_verdict="KILLED",
        )
        assert policy["passed"] is True, f"Auditor assertion policy failed: {policy}"
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)
