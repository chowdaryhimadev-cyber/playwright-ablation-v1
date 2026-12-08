"""Unit tests for TestPlanIR schema, deterministic IR compiler, and ts-morph AST emitter."""
import json
import subprocess
import pytest
from pathlib import Path

from schemas.test_plan_ir import (
    ActionKind,
    ActionStepIR,
    AssertionIR,
    AssertionKind,
    ContainerScopeIR,
    FrameSelectorIR,
    LocatorChainIR,
    MatchMode,
    PomMethodIR,
    ProvenanceTag,
    SpecCallIR,
    TestPlanIR,
)
from utils.ir_compiler import (
    build_locator_chain_ir,
    compile_trace_to_test_plan_ir,
    emit_test_plan_to_files,
    strip_counter_badge,
)


def test_schema_invariants_enforced():
    """Verify structural invariants are enforced at Pydantic parse time."""
    # Naked interactive role without container must raise ValueError (AST Rule 13)
    with pytest.raises(ValueError, match="forbidden without a ContainerScopeIR"):
        LocatorChainIR(
            property_name="nakedButton",
            role="button",
            match_mode=MatchMode.NONE,
        )

    # Empty value for EXACT mode must raise ValueError
    with pytest.raises(ValueError, match="requires a non-empty value"):
        LocatorChainIR(
            property_name="emptyBtn",
            role="button",
            match_mode=MatchMode.EXACT,
            value="",
        )

    # Collection container role auto-sets is_collection_container and collection_item_role
    loc = LocatorChainIR(
        property_name="itemsList",
        role="list",
        match_mode=MatchMode.EXACT,
        value="Items",
    )
    assert loc.is_collection_container is True
    assert loc.collection_item_role == "listitem"

    table_loc = LocatorChainIR(
        property_name="usersTable",
        role="table",
        match_mode=MatchMode.EXACT,
        value="Users",
    )
    assert table_loc.is_collection_container is True
    assert table_loc.collection_item_role == "row"


def test_schema_cross_validation_and_rule_16b():
    """Verify cross-validation detects undefined locators/methods and structural Rule 16b."""
    loc = LocatorChainIR(
        property_name="issuesList",
        role="list",
        match_mode=MatchMode.EXACT,
        value="Issues",
        is_collection_container=True,
    )
    method = PomMethodIR(
        method_name="clickList",
        steps=[ActionStepIR(kind=ActionKind.CLICK, target_property="issuesList")],
    )
    assertion = AssertionIR(
        obligation_id="O1",
        provenance=ProvenanceTag.EXPLICIT_INTENT,
        description="Verify list visible",
        kind=AssertionKind.TO_BE_VISIBLE,
        target_property="issuesList",
    )
    spec_flow = [
        SpecCallIR(step_type="goto", url_path="/"),
        SpecCallIR(step_type="pom_call", pom_method="clickList"),
        SpecCallIR(step_type="assertion", assertion=assertion),
    ]

    plan = TestPlanIR(
        module_name="issues",
        pom_class_name="IssuesPage",
        pom_instance_name="issuesPage",
        test_title="Verify issues",
        locators=[loc],
        methods=[method],
        spec_flow=spec_flow,
    )
    # Rule 16b: asserting .toBeVisible() on collection container must structurally flip assert_on_first_collection_item
    assert plan.spec_flow[2].assertion.assert_on_first_collection_item is True


def test_strip_counter_badge():
    """Verify dynamic counter badges are cleanly detected and normalized."""
    assert strip_counter_badge("Issues (29)") == ("Issues", True)
    assert strip_counter_badge("Invoices (14)") == ("Invoices", True)
    assert strip_counter_badge("Pull requests (1,234)") == ("Pull requests", True)
    assert strip_counter_badge("Home") == ("Home", False)
    assert strip_counter_badge("Settings (Beta)") == ("Settings (Beta)", False)


def test_ir_compiler_exact_vs_landmark_scoping():
    """Verify build_locator_chain_ir resolution hierarchy."""
    # Case 1: Unique across snapshot -> emit exact: true with no container
    target = {"role": "link", "name": "Writing tests"}
    snapshot = [("link", "Writing tests", "main", "")]
    loc1 = build_locator_chain_ir("writingTestsLink", target, snapshot)
    assert loc1.match_mode == MatchMode.EXACT
    assert loc1.value == "Writing tests"
    assert loc1.container is None
    assert loc1.nth_index is None

    # Case 2: Ambiguous across snapshot -> scope inside nearest named landmark
    target_ambig = {
        "role": "button",
        "name": "Submit",
        "landmark": {"role": "dialog", "name": "Payment Modal"},
    }
    snapshot_ambig = [
        ("button", "Submit", "main", ""),
        ("button", "Submit", "dialog", "Payment Modal"),
    ]
    loc2 = build_locator_chain_ir("submitButton", target_ambig, snapshot_ambig)
    assert loc2.container is not None
    assert loc2.container.role == "dialog"
    assert loc2.container.name == "Payment Modal"
    assert loc2.nth_index is None

    # Case 3: Dynamic counter badge
    target_badge = {"role": "tab", "name": "Issues (29)"}
    snapshot_badge = [("tab", "Issues (29)", "navigation", "")]
    loc3 = build_locator_chain_ir("issuesTab", target_badge, snapshot_badge)
    assert loc3.match_mode == MatchMode.ANCHORED_BADGE_REGEX
    assert loc3.value == "Issues"

    # Case 4: Target with named landmark preserves container scope across navigations
    target_landmark = {
        "role": "link",
        "name": "Issues (29)",
        "landmark": {"role": "navigation", "name": "Repository"},
    }
    snapshot_single = [("link", "Issues (29)", "navigation", "Repository")]
    loc4 = build_locator_chain_ir("issuesTab", target_landmark, snapshot_single)
    assert loc4.container is not None
    assert loc4.container.role == "navigation"
    assert loc4.container.name == "Repository"
    assert loc4.match_mode == MatchMode.ANCHORED_BADGE_REGEX
    assert loc4.value == "Issues"
    assert loc4.nth_index is None


def test_ir_compiler_unlabeled_button_in_row():
    """Verify unlabeled controls inside table rows / listitems (e.g. Meera Nair SVG button)."""
    target = {
        "role": "button",
        "name": "",
        "container_role": "row",
        "container_anchor_text": "Meera Nair",
    }
    loc = build_locator_chain_ir("actionButton", target, [])
    assert loc.match_mode == MatchMode.NONE
    assert loc.role == "button"
    assert loc.container is not None
    assert loc.container.role == "row"
    assert loc.container.regex_pattern == "Meera\\ Nair"


def test_ir_compiler_nested_iframes():
    """Verify multi-level iframe chain preservation."""
    target = {
        "role": "textbox",
        "name": "Enter OTP",
        "frames": [
            {"title": "Secure Billing Frame"},
            {"title": "3DS OTP Verification"},
        ],
    }
    loc = build_locator_chain_ir("otpInput", target, [])
    assert len(loc.frames) == 2
    assert loc.frames[0].title == "Secure Billing Frame"
    assert loc.frames[1].title == "3DS OTP Verification"

    # Also verify fallback extraction from playwright_locator string
    target_from_loc = {
        "role": "button",
        "name": "Confirm OTP",
        "playwright_locator": "locator('iframe[title=\"Secure Billing Frame\"]').contentFrame().locator('iframe[title=\"3DS OTP Verification\"]').contentFrame().getByRole('button', { name: 'Confirm OTP' })",
    }
    loc2 = build_locator_chain_ir("confirmOtpButton", target_from_loc, [])
    assert len(loc2.frames) == 2
    assert loc2.frames[0].title == "Secure Billing Frame"
    assert loc2.frames[1].title == "3DS OTP Verification"


def test_ts_emitter_end_to_end_ast_validation(tmp_path):
    """Verify end-to-end trace compilation, AST emission, and ast_validator approval."""
    import subprocess

    fake_trace = {
        "actions": [
            {
                "action": "click",
                "target": {
                    "role": "tab",
                    "name": "Issues (29)",
                    "snapshot_role_records": [("tab", "Issues (29)", "", "")],
                },
                "before_url": "https://github.com/microsoft/playwright",
                "after_url": "https://github.com/microsoft/playwright/issues",
            }
        ]
    }

    plan = compile_trace_to_test_plan_ir(
        module_name="issues",
        class_name="IssuesPage",
        test_title="Verify issues tab navigation",
        compact_trace=fake_trace,
        base_url="/",
    )

    pom_path = tmp_path / "pages" / "IssuesPage.ts"
    spec_path = tmp_path / "tests" / "Issues.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))

    assert pom_path.exists()
    assert spec_path.exists()

    pom_text = pom_path.read_text(encoding="utf-8")
    spec_text = spec_path.read_text(encoding="utf-8")

    # Verify anchored regex was emitted
    assert "/^Issues(?:\\s*[\\(\\[]?\\d[\\d,.]*[kKmM+]?[\\)\\]]?)?$/i" in pom_text
    # Verify awaited expect was emitted
    assert "await expect(page).toHaveURL(" in spec_text

    # Validate against ast_validator.js Mode B
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_path), str(spec_path)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"ast_validator failed:\n{res.stderr}\n{res.stdout}"
    assert "AST_VALIDATION_SUCCESS" in res.stdout


def test_ir_compiler_grounds_assertion_text_from_observed_dom_not_prompt(tmp_path: Path):
    """Verify that ungrounded prompt prose is never leaked into getByText, but grounds to live DOM."""
    import subprocess

    fake_trace = {
        "actions": [
            {
                "action": "click",
                "target": {
                    "role": "button",
                    "name": "Go to next page",
                    "snapshot_role_records": [("button", "Go to next page", "", "")],
                },
                "before_snapshot": """- main:
  - table:
    - row "TASK-1234":
      - cell "TASK-1234"
  - text: Page 2 of 4
  - button "Go to next page"
""",
            }
        ],
        "initial_rendered": {
            "controls": [
                {"role": "button", "text": "Go to next page", "textContent": "Go to next page"},
            ]
        },
    }

    workflow_outcomes = [
        {
            "outcome_id": "O1",
            "requested": "Click the 'Go to next page' button in the tasks table pagination and verify the page indicator updates to Page 2 of 4",
        }
    ]

    plan = compile_trace_to_test_plan_ir(
        module_name="examples_tasks",
        class_name="ExamplesTasksPage",
        test_title="Verify pagination updates page indicator",
        compact_trace=fake_trace,
        workflow_outcomes=workflow_outcomes,
        base_url="https://ui.shadcn.com/examples/tasks",
    )

    pom_path = tmp_path / "pages" / "ExamplesTasksPage.ts"
    spec_path = tmp_path / "tests" / "examples_tasks.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))

    assert pom_path.exists()
    assert spec_path.exists()

    pom_text = pom_path.read_text(encoding="utf-8")
    spec_text = spec_path.read_text(encoding="utf-8")

    # MUST assert on "Page 2 of 4"
    assert "Page 2 of 4" in pom_text
    # MUST NOT contain the ungrounded prompt sentence!
    assert "the page indicator updates to" not in pom_text
    assert "the page indicator updates to" not in spec_text

    # Mode B ast_validator check
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_path), str(spec_path)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"ast_validator failed:\n{res.stderr}\n{res.stdout}"
    assert "AST_VALIDATION_SUCCESS" in res.stdout













def test_ir_compiler_text_substring_and_ast_validation(tmp_path: Path):
    """Verify MatchMode.TEXT_SUBSTRING emits getByText and passes ast_validator."""
    plan = TestPlanIR(
        module_name="payment",
        pom_class_name="PaymentPage",
        pom_instance_name="paymentPage",
        test_title="FR-WORKFLOW-01: Verify Payment Verified",
        base_url_fallback="/",
        locators=[
            LocatorChainIR(
                property_name="paymentVerifiedText",
                match_mode=MatchMode.TEXT_SUBSTRING,
                value="Payment Verified",
            ),
        ],
        methods=[],
        spec_flow=[
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify payment verified",
                    kind=AssertionKind.TO_BE_VISIBLE,
                    target_property="paymentVerifiedText",
                ),
            ),
        ],
    )

    pom_path = tmp_path / "pages" / "PaymentPage.ts"
    spec_path = tmp_path / "tests" / "Payment.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))

    assert pom_path.exists()
    assert spec_path.exists()

    pom_text = pom_path.read_text(encoding="utf-8")
    assert 'getByText("Payment Verified")' in pom_text or "getByText('Payment Verified')" in pom_text

    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_path), str(spec_path)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"ast_validator failed:\n{res.stderr}\n{res.stdout}"
    assert "AST_VALIDATION_SUCCESS" in res.stdout

