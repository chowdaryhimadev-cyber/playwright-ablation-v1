import json

import pytest

import subprocess

from pathlib import Path

from schemas.test_plan_ir import (

    TestPlanIR,

    ObservedNode,

    ObservedNodeKind,

    AssertionIR,

    AssertionKind,

    ProvenanceTag,

    MatchMode,

    ContainerScopeIR,

    LocatorChainIR,

    PomMethodIR,

    SpecCallIR,

)

from utils.ir_compiler import (

    build_locator_chain_ir,

    compile_trace_to_test_plan_ir,

    compute_causal_deltas,

    emit_test_plan_to_files,

)

def test_observed_node_schema_rejection_ungrounded_ref():

    """Verify that an assertion referencing an unobserved node_id is rejected by TestPlanIR validation."""

    observed = {

        "D1": ObservedNode(

            node_id="D1",

            kind=ObservedNodeKind.TEXT,

            role="text",

            name="Page 2 of 4",

            exact_text="Page 2 of 4",

            landmark_role="main",

            in_causal_delta=True,

        )

    }

    # Assertion referencing a non-existent D99 node

    bad_spec = [

        SpecCallIR(

            step_type="assertion",

            assertion=AssertionIR(

                obligation_id="O1",

                provenance=ProvenanceTag.EXPLICIT_INTENT,

                description="Verify ungrounded text",

                kind=AssertionKind.TO_BE_VISIBLE,

                target_property="pageIndicator",

                observed_node_id="D99",  # NOT in observed_nodes!

            ),

        )

    ]

    with pytest.raises(ValueError) as excinfo:

        TestPlanIR(

            module_name="examples_tasks",

            pom_class_name="ExamplesTasksPage",

            pom_instance_name="examplesTasksPage",

            test_title="Test pagination",

            base_url_fallback="/",

            locators=[

                LocatorChainIR(

                    property_name="pageIndicator",

                    match_mode=MatchMode.TEXT_EXACT,

                    value="Page 2 of 4",

                    container=ContainerScopeIR(role="main", match_mode=MatchMode.NONE),

                )

            ],

            methods=[PomMethodIR(method_name="navigate", steps=[])],

            spec_flow=bad_spec,

            observed_nodes=observed,

        )

    assert "IR_UNGROUNDED_REF" in str(excinfo.value)

def test_observed_node_schema_accepts_valid_grounded_nodes():

    """Verify that TestPlanIR succeeds when observed_node_id matches observed_nodes."""

    observed = {

        "D1": ObservedNode(

            node_id="D1",

            kind=ObservedNodeKind.TEXT,

            role="text",

            name="Page 2 of 4",

            exact_text="Page 2 of 4",

            landmark_role="main",

            in_causal_delta=True,

        )

    }

    valid_spec = [

        SpecCallIR(

            step_type="assertion",

            assertion=AssertionIR(

                obligation_id="O1",

                provenance=ProvenanceTag.EXPLICIT_INTENT,

                description="Verify Page 2 of 4",

                kind=AssertionKind.TO_BE_VISIBLE,

                target_property="pageIndicator",

                observed_node_id="D1",

            ),

        )

    ]

    plan = TestPlanIR(

        module_name="examples_tasks",

        pom_class_name="ExamplesTasksPage",

        pom_instance_name="examplesTasksPage",

        test_title="Test pagination",

        base_url_fallback="/",

        locators=[

            LocatorChainIR(

                property_name="pageIndicator",

                match_mode=MatchMode.TEXT_EXACT,

                value="Page 2 of 4",

                container=ContainerScopeIR(role="main", match_mode=MatchMode.NONE),

            )

        ],

        methods=[PomMethodIR(method_name="navigate", steps=[])],

        spec_flow=valid_spec,

        observed_nodes=observed,

    )

    assert plan.observed_nodes["D1"].exact_text == "Page 2 of 4"

    assert plan.spec_flow[0].assertion.observed_node_id == "D1"

def test_row_container_scoping_omits_nth_when_unique():

    """Verify that an action button in a row with context_count=1 omits redundant .nth(0)."""

    target = {

        "role": "button",

        "name": "Open menu",

        "context": "TASK-8782",

        "context_count": "1",

        "context_index": "0",

        "observed_count": "25",

        "observed_index": "0",

    }

    loc = build_locator_chain_ir("openMenuButton", target, [])

    assert loc.container is not None

    assert loc.container.role == "row"

    assert loc.container.has_text == "TASK-8782"

    # Redundant .nth(0) MUST be omitted because context_count is 1

    assert loc.nth_index is None

def test_row_container_scoping_preserves_nth_when_ambiguous():

    """Verify that if a row contains multiple identical buttons (context_count > 1), nth_index is kept."""

    target = {

        "role": "button",

        "name": "Open menu",

        "context": "TASK-8782",

        "context_count": "2",

        "context_index": "1",

        "observed_count": "50",

        "observed_index": "3",

    }

    loc = build_locator_chain_ir("openMenuButton", target, [])

    assert loc.container is not None

    assert loc.container.role == "row"

    assert loc.container.has_text == "TASK-8782"

    assert loc.nth_index == 1

def test_shortcut_regex_is_anchored():

    """Verify that dynamic shortcut symbols (like Delete ⌘⌫) produce an anchored regex pattern."""

    trace = {

        "actions": [

            {

                "action": "click",

                "target": {"role": "button", "name": "Open menu", "context": "TASK-8782", "context_count": "1"},

                "before_snapshot": "- main:\n  - button \"Open menu\"\n",

            }

        ],

        "snapshots": {

            "initial": "- main:\n  - button \"Open menu\"\n",

            "after": "- main:\n  - button \"Open menu\"\n  - menu:\n    - menuitem \"Delete ⌘⌫\"\n",

        },

    }

    outcomes = [{"outcome_id": "O1", "requested": "verify Delete menu item is visible"}]

    plan = compile_trace_to_test_plan_ir("tasks", "TasksPage", "Verify delete", trace, outcomes)

    delete_loc = [l for l in plan.locators if "delete" in l.property_name.lower()][0]

    assert delete_loc.match_mode == MatchMode.REGEX

    assert delete_loc.value.startswith("^Delete")

    assert delete_loc.value.endswith("$")

def test_paraphrased_prompt_binds_to_causal_delta_without_prompt_string():

    """Verify that a paraphrased prompt without 'Page 2 of 4' binds to causal delta D1."""

    trace = {

        "actions": [

            {

                "action": "click",

                "target": {"role": "button", "name": "Go to next page"},

                "before_snapshot": "- main:\n  - text: Page 1 of 4\n  - button \"Go to next page\"\n",

            }

        ],

        "snapshots": {

            "initial": "- main:\n  - text: Page 1 of 4\n  - button \"Go to next page\"\n",

            "after": "- main:\n  - text: Page 2 of 4\n  - button \"Go to next page\"\n",

        },

    }

    # Notice: 'Page 2 of 4' is NOT in the prompt!

    outcomes = [{"outcome_id": "O1", "requested": "Click the Go to next page button and confirm the table advances to the second page."}]

    plan = compile_trace_to_test_plan_ir("tasks", "TasksPage", "Pagination test", trace, outcomes)

    page_loc = [l for l in plan.locators if "page" in l.property_name.lower() and l.role != "button"][0]

    assert page_loc.value == "Page 2 of 4"

    assert page_loc.match_mode == MatchMode.TEXT_EXACT

    assert plan.spec_flow[-1].assertion.observed_node_id is not None

def test_repair_integrity_blocks_assertion_modifications():

    """Verify validators/repair_integrity.js rejects patches mutating expect(...) or inserting test.skip."""

    before_code = """

import { test, expect } from '@playwright/test';

test('sample test', async ({ page }) => {

  await page.getByRole('button', { name: 'Submit' }).click();

  await expect(page.getByText('Success')).toBeVisible();

});

"""

    # Mutated assertion: .toBeVisible() -> .not.toBeVisible()

    tampered_assertion = """

import { test, expect } from '@playwright/test';

test('sample test', async ({ page }) => {

  await page.getByRole('button', { name: 'Submit' }).click();

  await expect(page.getByText('Success')).not.toBeVisible();

});

"""

    input_json = json.dumps({"before": before_code, "after": tampered_assertion})

    res = subprocess.run(["node", "validators/repair_integrity.js"], input=input_json, capture_output=True, text=True)

    out = json.loads(res.stdout) if res.stdout else {}

    assert out.get("assertions_unchanged") is False

    assert out.get("passed") is False

    # Inserted test.skip

    skip_tamper = """

import { test, expect } from '@playwright/test';

test.skip('sample test', async ({ page }) => {

  await page.getByRole('button', { name: 'Submit' }).click();

  await expect(page.getByText('Success')).toBeVisible();

});

"""

    input_skip = json.dumps({"before": before_code, "after": skip_tamper})

    res_skip = subprocess.run(["node", "validators/repair_integrity.js"], input=input_skip, capture_output=True, text=True)

    assert res_skip.returncode == 2

def test_cross_platform_shortcut_normalization_23_cases():

    """

    Verify AccName 1.2 cross-platform keyboard shortcut normalization across all 23 evaluation cases.

    Guarantees 100% recall on Windows/Linux text tokens, macOS glyphs, bracketed/parenthesized forms,

    leading/RTL placements, zero-whitespace concatenations, and 0% false positives on destructive commands.

    """

    import re

    from utils.ir_compiler import (

        separate_accessible_name_and_shortcut,

        build_bounded_shortcut_regex,

    )

    positive_cases = [

        ("Delete", "Delete", False),

        ("Delete ⌘⌫", "Delete", False),

        ("Delete⌘⌫", "Delete", False),

        ("Delete (⌘⌫)", "Delete", False),

        ("Delete [⌘⌫]", "Delete", False),

        ("Delete Ctrl+D", "Delete", False),

        ("Delete (Ctrl+D)", "Delete", False),

        ("Delete [Ctrl+D]", "Delete", False),

        ("Delete Shift+Del", "Delete", False),

        ("Delete Del", "Delete", False),

        ("Delete Alt+Backspace", "Delete", False),

        ("Delete ↩", "Delete", False),

        ("Delete ⎋", "Delete", False),

        ("Delete ⌦", "Delete", False),

        ("Delete ⇥", "Delete", False),

        ("⌘⌫ Delete", "Delete", True),

        ("[Ctrl+D] Delete", "Delete", True),

        ("Delete Ctrl+Shift+D", "Delete", False),

        ("Delete F2", "Delete", False),

    ]

    negative_cases = [

        "Delete ⌘⌫ forever",

        "Delete forever",

        "Delete account",

        "Cancel",

    ]

    for raw, expected_base, expected_prefix in positive_cases:

        base, shortcut, is_pref = separate_accessible_name_and_shortcut(raw)

        assert base == expected_base, f"Failed base extraction for {raw!r}: got {base!r}"

        assert is_pref == expected_prefix, f"Failed prefix detection for {raw!r}: got {is_pref}"

        regex_pattern = build_bounded_shortcut_regex(base, is_prefix=is_pref)

        compiled = re.compile(regex_pattern, re.IGNORECASE)

        assert compiled.match(raw), f"Pattern {regex_pattern!r} failed to match positive case {raw!r}"

    # Bounded suffix regex for base "Delete"

    base_regex = re.compile(build_bounded_shortcut_regex("Delete"), re.IGNORECASE)

    for raw in negative_cases:

        assert not base_regex.match(raw), f"Negative case {raw!r} falsely matched bounded regex!"

def test_portal_aware_menu_scoping_never_nested_in_row():

    """

    Verify that menuitem actions are always scoped to ContainerScopeIR(role='menu')

    and never nested inside table row containers, enforcing Radix/MUI portal semantics.

    """

    target = {

        "role": "menuitem",

        "name": "Delete ⌘⌫",

        "context": "TASK-8782",

        "container_role": "row",  # Even if trigger was inside a row!

        "container_anchor_text": "TASK-8782",

    }

    loc = build_locator_chain_ir("deleteMenuitem", target, [])

    assert loc.container is not None

    assert loc.container.role == "menu"  # Explicitly scoped to [role='menu']

    assert loc.container.role != "row"

    assert loc.match_mode == MatchMode.REGEX

    assert loc.value.startswith("^Delete")

    assert loc.nth_index is None  # Strict-mode cardinality: no .first() or .nth() bypass

def test_verify_before_promote_gate_blocks_missing_element_skyvern_9315():

    """

    Verify that VerifyBeforePromoteGate blocks promotion if any leaf action

    reported a missing element, preventing silent false passes (Skyvern #9315 anti-pattern).

    """

    from schemas import VerifyBeforePromoteGate, QualificationStatus, TestExecutionResultsModel

    failed_leaf_receipts = [

        {"action": "click", "target": "Create Ticket", "executed": False, "failed_missing_element": True}

    ]

    exec_res = [TestExecutionResultsModel(exit_code=0, passed=True, assertions_executed=1)]

    status, golden, reason = VerifyBeforePromoteGate.evaluate_promotion(

        module="helpdesk",

        execution_results=exec_res,

        leaf_action_receipts=failed_leaf_receipts,

        pom_path="dummy_pom.ts",

        spec_path="dummy_spec.ts",

        required_clean_runs=1,

    )

    assert status == QualificationStatus.CAPABILITY_GAP

    assert golden is None

    assert "missing" in reason.lower() or "failed" in reason.lower()

def test_verify_before_promote_gate_burn_in_qualification():

    """

    Verify that VerifyBeforePromoteGate requires the specified burn-in clean runs

    before promoting a test to CERTIFIED with an immutable golden baseline.

    """

    import tempfile

    from schemas import VerifyBeforePromoteGate, QualificationStatus, TestExecutionResultsModel

    with (
        tempfile.NamedTemporaryFile("w", suffix=".ts", delete=False) as pf,
        tempfile.NamedTemporaryFile("w", suffix=".ts", delete=False) as sf,
    ):

        pf.write("export class DummyPage {}")

        sf.write("test('dummy', () => {});")

        pom_p, spec_p = pf.name, sf.name

    try:

        # Incomplete burn-in: only 2 of 3 runs

        runs_2 = [

            TestExecutionResultsModel(exit_code=0, passed=True, assertions_executed=1),

            TestExecutionResultsModel(exit_code=0, passed=True, assertions_executed=1),

        ]

        status, golden, _ = VerifyBeforePromoteGate.evaluate_promotion(

            "module_a", runs_2, [{"action": "click", "executed": True}], pom_p, spec_p, required_clean_runs=3

        )

        assert status == QualificationStatus.PROBATION

        assert golden is None

        # Complete burn-in: 3 of 3 clean runs

        runs_3 = runs_2 + [TestExecutionResultsModel(exit_code=0, passed=True, assertions_executed=1)]

        status, golden, _ = VerifyBeforePromoteGate.evaluate_promotion(

            "module_a", runs_3, [{"action": "click", "executed": True}], pom_p, spec_p, required_clean_runs=3

        )

        assert status == QualificationStatus.CERTIFIED

        assert golden is not None

        assert golden.consecutive_clean_runs == 3

        assert len(golden.baseline_hash) == 64

    finally:

        Path(pom_p).unlink(missing_ok=True)

        Path(spec_p).unlink(missing_ok=True)

@pytest.mark.asyncio

async def test_self_healing_pre_certification_guard_clause_rejects_uncertified():

    """

    Verify that SelfHealingPREngine refuses to heal any spec in PROBATION/CAPABILITY_GAP

    or lacking a golden baseline, returning POLICY_DENIED_UNCERTIFIED without filing false incidents.

    """

    from agents.self_healing_pr_engine import SelfHealingPREngine

    from schemas import TriageAnalysisModel, FailureRootCause, QualificationStatus, LifecycleStatus

    engine = SelfHealingPREngine()

    triage = TriageAnalysisModel(

        module="demo/probation_spec",

        module_slug="demo_probation",

        test_title="Probation test",

        root_cause=FailureRootCause.LOCATOR_DRIFT,

        failing_locator="getByRole('button', { name: 'Old' })",

        repaired_locator="getByRole('button', { name: 'New' })",

        stack_trace_snippet="Element not found",

    )

    contract = await engine.attempt_healing(

        module="demo/probation_spec",

        triage=triage,

        spec_path=Path("dummy.spec.ts"),

        base_url="https://example.com",

        qualification_status=QualificationStatus.PROBATION,

        golden_baseline=None,  # No golden baseline!

    )

    assert contract.status == LifecycleStatus.ESCALATED

    assert "POLICY_DENIED_UNCERTIFIED" in contract.verification_logs

    assert contract.unified_diff == ""

def test_crud_dynamic_unique_payload_persistence_readback():

    """

    Verify that an input fill action creates a persistence readback assertion in spec_flow,

    ensuring positive write mutations are verified in destination DOM.

    """

    trace = {

        "actions": [

            {

                "action": "type",

                "target": {"role": "textbox", "name": "Reply"},

                "value": "Support message ticket-98234",

            },

            {

                "action": "click",

                "target": {"role": "button", "name": "Send Reply"},

            }

        ],

        "snapshots": {

            "initial": "- main:\n  - textbox \"Reply\"\n  - button \"Send Reply\"\n",

            "after": "- main:\n  - text: Support message ticket-98234\n",

        },

    }

    plan = compile_trace_to_test_plan_ir("helpdesk", "HelpdeskPage", "Reply test", trace)

    readback_locs = [l for l in plan.locators if "readback" in l.property_name.lower()]

    assert len(readback_locs) >= 1

    assert readback_locs[0].value == "Support message ticket-98234"

    assert any("readback" in str(c.assertion.target_property) for c in plan.spec_flow if c.assertion)

def test_spec_emitter_injects_pre_run_ephemeral_state_reset():

    """


    before page navigation in *.spec.ts for zero-state pollution across test runs.

    """

    import tempfile

    from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files

    trace = {

        "actions": [{"action": "click", "target": {"role": "button", "name": "Go"}}],

        "snapshots": {"initial": "- main:\n  - button \"Go\"\n"},

    }

    plan = compile_trace_to_test_plan_ir("clean_run", "CleanRunPage", "Clean test", trace)

    with (
        tempfile.NamedTemporaryFile("w", suffix="Page.ts", delete=False) as pf,
        tempfile.NamedTemporaryFile("w", suffix=".spec.ts", delete=False) as sf,
    ):

        pom_out = pf.name

        spec_out = sf.name

    try:

        emit_test_plan_to_files(plan, pom_out, spec_out)

        spec_content = Path(spec_out).read_text(encoding="utf-8")

        assert "addInitScript" in spec_content
        assert "clearCookies" in spec_content


    finally:

        Path(pom_out).unlink(missing_ok=True)

        Path(spec_out).unlink(missing_ok=True)


def test_zero_benchmark_hardcoding_in_compiler_sources():
    """Verify compiler and explorer source files never hardcode benchmark domains, URLs, or demo text."""
    import re

    repo_root = Path(__file__).resolve().parents[1]
    target_files = [
        repo_root / "utils" / "ir_compiler.py",
        repo_root / "agents" / "flow_explorer.py",
        repo_root / "agents" / "surgeon_unified.py",
        repo_root / "validators" / "ts_emitter.ts",
    ]
    forbidden_terms = [
        "saucedemo",
        "sauce labs",
        "the-internet",
        "herokuapp",
        "ycombinator",
        "todomvc",
        "parabank",
        "demoblaze",
        "uitestingplayground",
        "practice-automation",
        "globalsqa",
        "demoqa",
        "letcode",
        "shadcn",
        "booking.com",
    ]
    pattern = re.compile("|".join(re.escape(term) for term in forbidden_terms), re.IGNORECASE)

    violations: list[str] = []
    for file_path in target_files:
        assert file_path.exists(), f"Missing expected compiler source file: {file_path}"
        text = file_path.read_text(encoding="utf-8")
        for match in pattern.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            violations.append(f"{file_path.relative_to(repo_root)}:{line_no}: {match.group(0)!r}")

    assert not violations, f"Benchmark hardcoding detected in compiler sources: {violations}"


@pytest.mark.asyncio
async def test_surgeon_never_falls_back_to_legacy_llm_on_compiler_error_or_empty_interactive_trace(monkeypatch, tmp_path: Path):
    """Verify SurgeonAgent never falls back to legacy LLM codegen on compiler exceptions or 0-action interactive traces."""
    from unittest.mock import AsyncMock
    import utils.ir_compiler as ir_compiler
    import utils.workflow_decisions as workflow_decisions
    import agents.surgeon_unified as surgeon_mod
    from schemas.test_plan_ir import IRCompilationError
    from agents.surgeon_unified import SurgeonAgent

    surgeon = SurgeonAgent.__new__(SurgeonAgent)
    surgeon.log = type("FakeLog", (), {
        "info": staticmethod(lambda *a, **kw: None),
        "warning": staticmethod(lambda *a, **kw: None),
        "error": staticmethod(lambda *a, **kw: None),
        "debug": staticmethod(lambda *a, **kw: None),
    })()

    monkeypatch.setattr(surgeon_mod.PipelineContext, "load", staticmethod(lambda *a, **kw: None))
    monkeypatch.setattr(surgeon_mod.PipelineContext, "create", staticmethod(lambda *a, **kw: None))
    monkeypatch.setattr(surgeon_mod, "get_pom_path", lambda m: tmp_path / "pages" / f"{m}Page.ts")
    monkeypatch.setattr(surgeon_mod, "get_spec_path", lambda m: tmp_path / "tests" / f"{m}.spec.ts")
    monkeypatch.setattr(surgeon_mod, "artifact_path", lambda p: Path(p) if Path(p).is_absolute() else (tmp_path / p))
    monkeypatch.setattr(surgeon_mod, "load_test_data", lambda: "{}")
    monkeypatch.setattr(surgeon_mod, "audit_prd_against_live_dom", lambda **kw: (kw.get("requirements", []), []))
    monkeypatch.setattr(surgeon_mod, "update_handoff_contract", lambda *a, **kw: None)

    llm_mock = AsyncMock(side_effect=AssertionError("Legacy LLM codegen MUST NOT be called"))
    monkeypatch.setattr(workflow_decisions, "request_decision", llm_mock)

    # 1. Interactive 0-action / baseline_only trace must raise IRCompilationError without calling LLM
    empty_interactive_scenario = {
        "module": "checkout",
        "target_url": "https://example.com/checkout",
        "requirements": [{"req_id": "FR-1", "description": "Complete checkout"}],
        "workflow_observations": {
            "status": "baseline_only",
            "actions": [],
            "initial_snapshot": '- main:\n  - button "Pay"\n',
        },
    }
    with pytest.raises(IRCompilationError, match="0 observed actions"):
        await surgeon._generate_module_test(empty_interactive_scenario)
    assert llm_mock.await_count == 0

    # 2. Non-IRCompilationError exception during compile_trace_to_test_plan_ir must re-raise loudly without calling LLM
    monkeypatch.setattr(
        ir_compiler,
        "compile_trace_to_test_plan_ir",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("unexpected compiler crash")),
    )
    readonly_scenario = {
        "module": "about",
        "target_url": "https://example.com/about",
        "requirements": [{"req_id": "FR-1", "description": "Verify about page"}],
        "workflow_observations": {
            "status": "read_only_observed",
            "actions": [],
            "initial_snapshot": '- main:\n  - heading "About Us"\n',
        },
    }
    with pytest.raises(RuntimeError, match="unexpected compiler crash"):
        await surgeon._generate_module_test(readonly_scenario)
    assert llm_mock.await_count == 0
