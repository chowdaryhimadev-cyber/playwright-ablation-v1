"""Regression tests for Pass 2: interleaved checkpoints, observed entity binding, rename-invariant validation, assertions_executed, and selective business-action ablation."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from engine.execution_evidence import inspect_source_closure, read_execution_results
from schemas.test_plan_ir import AssertionCheckpoint, AssertionKind, CheckpointCategory
from utils.assertion_policy import (
    inspect_assertions,
    inspect_outcome_assertion_coverage,
    validate_checkpoint_semantics,
)
from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files
from validators.action_ablation import ablate_workflow_actions, run_action_ablation


def test_create_complete_filter_delete_emits_interleaved_checkpoints(tmp_path: Path):
    s0 = "Page URL: https://example.com/tasks\n- main:\n  - textbox \"New Task\" [ref=e1]\n"
    s1 = (
        "Page URL: https://example.com/tasks\n- main:\n  - textbox \"New Task\" [ref=e1]\n"
        "  - list:\n    - listitem:\n      - checkbox \"Toggle Item\" [ref=e2]\n      - text: Prepare design review\n"
        "  - link \"Completed\" [ref=e3]\n"
    )
    s2 = (
        "Page URL: https://example.com/tasks\n- main:\n  - textbox \"New Task\" [ref=e1]\n"
        "  - list:\n    - listitem:\n      - checkbox \"Toggle Item\" [checked] [ref=e2]\n      - text: Prepare design review\n"
        "  - link \"Completed\" [ref=e3]\n"
    )
    s3 = (
        "Page URL: https://example.com/tasks#/completed\n- main:\n  - textbox \"New Task\" [ref=e1]\n"
        "  - list:\n    - listitem:\n      - checkbox \"Toggle Item\" [checked] [ref=e2]\n      - text: Prepare design review\n"
        "      - button \"Delete\" [ref=e4]\n"
        "  - link \"Completed\" [ref=e3]\n"
    )
    s4 = "Page URL: https://example.com/tasks#/completed\n- main:\n  - textbox \"New Task\" [ref=e1]\n"

    trace = {
        "status": "observed",
        "initial_snapshot": s0,
        "snapshots": [s0, s1, s2, s3, s4],
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "Prepare design review",
                "submit": True,
                "target": {"role": "textbox", "name": "New Task"},
                "before_url": "https://example.com/tasks",
                "after_url": "https://example.com/tasks",
                "before_snapshot": s0,
                "after_snapshot": s1,
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "checkbox", "name": "Toggle Item"},
                "before_url": "https://example.com/tasks",
                "after_url": "https://example.com/tasks",
                "before_snapshot": s1,
                "after_snapshot": s2,
            },
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "link", "name": "Completed"},
                "before_url": "https://example.com/tasks",
                "after_url": "https://example.com/tasks#/completed",
                "before_snapshot": s2,
                "after_snapshot": s3,
            },
            {
                "sequence": 3,
                "action": "click",
                "target": {"role": "button", "name": "Delete"},
                "before_url": "https://example.com/tasks#/completed",
                "after_url": "https://example.com/tasks#/completed",
                "before_snapshot": s3,
                "after_snapshot": s4,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/tasks",
        class_name="TasksPage",
        test_title="FR-1: Create 'Prepare design review', mark completed, filter completed, delete, verify removed.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Create, complete, filter, delete task.", "assertion_required": True}],
        base_url="https://example.com/tasks",
    )
    assert len(ir.checkpoints) == 4
    assert [cp.assertion_type for cp in ir.checkpoints] == [
        AssertionKind.TO_BE_VISIBLE,
        AssertionKind.TO_BE_CHECKED,
        AssertionKind.TO_BE_VISIBLE,
        AssertionKind.NOT_TO_BE_VISIBLE,
    ]
    assert len(ir.methods) == 4
    pom_path = tmp_path / "pages" / "tasksPage.ts"
    spec_path = tmp_path / "tests" / "tasks.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert "executeStep1()" in spec_code
    assert "executeStep2()" in spec_code
    assert ".toBeChecked()" in spec_code
    assert ".not.toBeVisible()" in spec_code
    assert spec_code.index("executeStep1()") < spec_code.index(".toBeVisible()") < spec_code.index("executeStep2()") < spec_code.index(".toBeChecked()") < spec_code.index(".not.toBeVisible()")


def test_generic_chrome_heading_rejected_in_favor_of_observed_entity_and_quantity(tmp_path: Path):
    s0 = "Page URL: https://example.com/catalog\n- main:\n  - generic:\n    - paragraph: Canvas Tote\n    - generic [cursor=pointer]: Add to cart\n  - link \"Cart\" [ref=e2]\n"
    s1 = (
        "Page URL: https://example.com/view_cart\n- main:\n  - heading \"Cart\" [level=1]\n"
        "  - table:\n    - row \"Canvas Tote $25 1\":\n      - cell \"Canvas Tote\"\n      - cell \"$25\"\n      - cell \"1\"\n"
    )
    trace = {
        "status": "observed",
        "initial_snapshot": s0,
        "snapshots": [s0, s1],
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {"role": "generic", "name": "Add to cart", "container_anchor_text": "Canvas Tote"},
                "before_url": "https://example.com/catalog",
                "after_url": "https://example.com/catalog",
                "before_snapshot": s0,
                "after_snapshot": s0,
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "link", "name": "Cart"},
                "before_url": "https://example.com/catalog",
                "after_url": "https://example.com/view_cart",
                "before_snapshot": s0,
                "after_snapshot": s1,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/catalog",
        class_name="CatalogPage",
        test_title="FR-2: Add 'Canvas Tote' to cart, open Cart, verify product name and quantity.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Open Cart and verify product name and quantity.", "assertion_required": True}],
        base_url="https://example.com/catalog",
    )
    pom_path = tmp_path / "pages" / "catalogPage.ts"
    spec_path = tmp_path / "tests" / "catalog.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert '("Canvas Tote")' in spec_code
    assert '("Cart")' not in spec_code
    # Validate checkpoint semantics rejects bare generic chrome directly
    bad_cp = AssertionCheckpoint(
        step_id="step_2",
        requirement_id="O1",
        expected_state="Cart heading visible",
        target_node_or_container="Cart",
        assertion_type=AssertionKind.TO_CONTAIN_TEXT,
        expected_value="Cart",
        category=CheckpointCategory.WORKFLOW_OUTCOME,
    )
    assert validate_checkpoint_semantics([bad_cp])["passed"] is False


def test_assertion_policy_is_rename_invariant():
    outcomes = [
        {
            "outcome_id": "O1",
            "requested": "Enter first name 'Alex' and verify order confirmation name and total.",
            "assertion_required": True,
        }
    ]
    spec_a = """
import { test, expect } from '@playwright/test';
test('order confirmation', async ({ page }) => {
  // [PROVENANCE: EXPLICIT_INTENT] O1: Verify confirmation text
  await expect(homePage.thankYouForHeadingName).toHaveText("Thank you for your order!");
});
"""
    spec_b = spec_a.replace("thankYouForHeadingName", "arbitraryOpaqueLocator42")

    res_a = inspect_outcome_assertion_coverage(spec_a, outcomes, inspect_assertions(spec_a))
    res_b = inspect_outcome_assertion_coverage(spec_b, outcomes, inspect_assertions(spec_b))
    assert res_a["passed"] is True, res_a
    assert res_b["passed"] is True, res_b
    assert res_a == res_b


def test_assertions_executed_counts_all_executed_expect_calls(tmp_path: Path):
    spec_file = tmp_path / "checkout.spec.ts"
    spec_source = (
        "import { test, expect } from '@playwright/test';\n"
        "test('checkout flow', async ({ page }) => {\n"
        "  await expect(page).toHaveURL(/\\/complete/i);\n"
        "  await expect(page.getByRole('heading')).toHaveText('Done');\n"
        "});\n"
    )
    spec_file.write_bytes(spec_source.encode("utf-8"))
    target = str(spec_file.resolve())
    manifest = inspect_assertions(spec_file.read_bytes().decode("utf-8"))
    closure = {"files": inspect_source_closure(spec_file)}
    test_decl = manifest["tests"][0]
    a_url = test_decl["assertions"][0]
    a_txt = test_decl["assertions"][1]

    exec_json = tmp_path / "execution.json"
    exec_json.write_text(
        json.dumps({
            "version": 1,
            "run_id": "run-test-1",
            "execution_id": "exec-test-1",
            "runner_status": "passed",
            "runner_errors": 0,
            "source_closures": {target: closure},
            "manifests": {target: manifest},
            "planned": [
                {"test_id": "t1", "file": target, "line": test_decl["line"]}
            ],
            "tests": [
                {
                    "test_id": "t1",
                    "file": target,
                    "line": test_decl["line"],
                    "retry": 0,
                    "status": "passed",
                    "expected_status": "passed",
                    "unmatched_assertions": 0,
                    "source_unchanged": True,
                    "started_at_ms": 1000,
                    "completed_at_ms": 1200,
                    "assertions": [
                        {
                            "matcher": a_url["matcher"],
                            "meaningful": a_url["meaningful"],
                            "provenance": a_url.get("provenance"),
                            "failed": False,
                            "line": a_url["start"]["line"],
                            "column": a_url["start"]["column"],
                        },
                        {
                            "matcher": a_txt["matcher"],
                            "meaningful": a_txt["meaningful"],
                            "provenance": a_txt.get("provenance"),
                            "failed": False,
                            "line": a_txt["start"]["line"],
                            "column": a_txt["start"]["column"],
                        },
                    ],
                    "queries": [],
                }
            ],
        }),
        encoding="utf-8",
    )
    res = read_execution_results(exec_json, spec_file, "run-test-1", 0)
    assert res.passed is True, res.runner_error
    assert res.assertions_executed == 2


def test_selective_business_ablation_exposes_nav_only_and_excludes_infra_errors(tmp_path: Path):
    pom = """
export class ShopPage {
  public async executeWorkflow(): Promise<void> {
    await this.productsLink.click();
    await this.addToCartButton.click();
    await this.cartLink.click();
  }
}
"""
    spec = """
import { test, expect } from '@playwright/test';
test('nav only', async ({ page }) => {
  await page.goto('https://example.com');
  await shopPage.executeWorkflow();
  await expect(page).toHaveURL(/cart/);
});
"""
    _, _, full_lines = ablate_workflow_actions(pom, spec, mode="full_workflow")
    _, _, biz_lines = ablate_workflow_actions(pom, spec, mode="business_action")
    assert len(full_lines) == 3
    assert biz_lines == ["await this.addToCartButton.click();"]

    spec_file = tmp_path / "tests" / "shop.spec.ts"
    pom_file = tmp_path / "pages" / "shopPage.ts"
    spec_file.parent.mkdir(parents=True)
    pom_file.parent.mkdir(parents=True)
    spec_file.write_text(spec, encoding="utf-8")
    pom_file.write_text(pom, encoding="utf-8")

    # 1. Full workflow fails (KILLED), but selective business_action PASSES (SURVIVED) -> combined SURVIVED!
    class _Proc:
        def __init__(self, rc: int, out: str) -> None:
            self.returncode = rc
            self.stdout = out
            self.stderr = ""

    with patch("validators.action_ablation.subprocess.run") as mock_run:
        mock_run.side_effect = [
            _Proc(1, "Error: expect(page).toHaveURL(/cart/) failed"),
            _Proc(0, "1 passed"),
        ]
        res = run_action_ablation(spec_file, pom_file, normal_passed=True)
        assert res["verdict"] == "SURVIVED"
        assert res["ablation_mode"] == "business_action"
        assert "full_workflow" in res["modes"] and "business_action" in res["modes"]

    # 2. Infrastructure / network timeout error is NEVER classified as KILLED
    with patch("validators.action_ablation.subprocess.run") as mock_run:
        mock_run.return_value = _Proc(1, "Error: page.goto: Timeout 15000ms exceeded. net::ERR_CONNECTION_REFUSED")
        res_infra = run_action_ablation(spec_file, pom_file, normal_passed=True)
        assert res_infra["verdict"] == "ERROR"
        assert res_infra["infra_error_excluded"] is True
        assert res_infra["workflow_related_failure"] is False


def test_milestone_classification_submit_precedes_toggle():
    from agents.explorer_v2.ledger import decompose_workflow_milestones

    ms_checkout = decompose_workflow_milestones("Proceed to checkout, enter details, and complete checkout.")
    kinds = {m.clause.lower(): m.kind for m in ms_checkout}
    assert kinds["complete checkout"] == "submit"

    ms_todo = decompose_workflow_milestones("Create a task named 'Review PR' and mark it completed.")
    todo_kinds = {m.clause.lower(): m.kind for m in ms_todo}
    assert todo_kinds["mark it completed"] == "toggle"


def test_single_cross_origin_link_attempt_recovers_without_aborting_workflow():
    import asyncio
    from agents.explorer_v2.runner import FlowExplorerV2Runner
    from tests.test_explorer_v2 import _FakeMCP

    snap0 = """Page URL: https://example.com/app
- main:
  - link "External Docs" [ref=e1]:
    - /url: https://external.example.org/docs
  - button "Continue" [ref=e2]
"""
    snap1 = """Page URL: https://example.com/app/done
- main:
  - heading "Completed" [ref=e3]
"""
    mcp = _FakeMCP([snap0, snap1])
    prompts: list[str] = []
    decs = iter([
        {"action": "click", "target_id": 0, "reason": "Accidentally try external link"},
        {"action": "click", "target_id": 1, "reason": "Recover by clicking in-origin Continue"},
        {
            "action": "finish",
            "goal_achieved": True,
            "is_request_satisfied": True,
            "success": True,
            "reason": "Reached done page",
        },
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts.append(prompt)
        return next(decs)

    obs = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/app", decision_fn=_dec).run(
            "https://example.com/app",
            "Click Continue and verify Completed heading is visible.",
        )
    )
    assert obs["status"] == "observed"
    assert len(obs["actions"]) == 1
    assert any("Stay on the current origin" in p for p in prompts)


def test_columnheader_rejected_in_favor_of_data_cell_entity(tmp_path: Path):
    s0 = "Page URL: https://example.com/shop\n- main:\n  - generic:\n    - paragraph: Leather Wallet\n    - generic [cursor=pointer]: Add to cart\n  - link \"Cart\" [ref=e2]\n"
    s1 = (
        "Page URL: https://example.com/view_cart\n- main:\n"
        "  - table:\n"
        "    - row \"Item Price Quantity Total\":\n"
        "      - columnheader \"Item\"\n"
        "      - columnheader \"Price\"\n"
        "      - columnheader \"Quantity\"\n"
        "      - columnheader \"Total\"\n"
        "    - row \"Leather Wallet $45 1 $45\":\n"
        "      - cell \"Leather Wallet\"\n"
        "      - cell \"$45\"\n"
        "      - cell \"1\"\n"
        "      - cell \"$45\"\n"
    )
    trace = {
        "status": "observed",
        "initial_snapshot": s0,
        "snapshots": [s0, s1],
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {"role": "generic", "name": "Add to cart", "container_anchor_text": "Leather Wallet"},
                "before_url": "https://example.com/shop",
                "after_url": "https://example.com/shop",
                "before_snapshot": s0,
                "after_snapshot": s0,
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "link", "name": "Cart"},
                "before_url": "https://example.com/shop",
                "after_url": "https://example.com/view_cart",
                "before_snapshot": s0,
                "after_snapshot": s1,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/shop",
        class_name="ShopPage",
        test_title="FR-3: Add 'Leather Wallet' to cart, open cart, verify exact product name and quantity.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Open cart and verify exact product name and quantity.", "assertion_required": True}],
        base_url="https://example.com/shop",
    )
    pom_path = tmp_path / "pages" / "shopPage.ts"
    spec_path = tmp_path / "tests" / "shop.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert '"Leather Wallet"' in spec_code
    assert 'toContainText("Quantity")' not in spec_code
    assert 'toHaveText("Quantity")' not in spec_code


def test_coupled_action_selective_ablation_routes_to_destination_for_assertion_proof(tmp_path: Path):
    pom = """
export class StorePage {
  public async executeWorkflow(): Promise<void> {
    await this.productsLink.click();
    await this.addToCartGeneric.click();
    await this.viewCartLink.click();
  }
}
"""
    spec = """
import { test, expect } from '@playwright/test';
test('cart entity', async ({ page }) => {
  await page.goto('https://example.com');
  await storePage.executeWorkflow();
  await expect(page).toHaveURL(/\\/view_cart/i);
  await expect(storePage.itemCell).toContainText('Blue Top');
});
"""
    spec_file = tmp_path / "tests" / "store.spec.ts"
    pom_file = tmp_path / "pages" / "storePage.ts"
    spec_file.parent.mkdir(parents=True)
    pom_file.parent.mkdir(parents=True)
    spec_file.write_text(spec, encoding="utf-8")
    pom_file.write_text(pom, encoding="utf-8")

    class _Proc:
        def __init__(self, rc: int, out: str) -> None:
            self.returncode = rc
            self.stdout = out
            self.stderr = ""

    # 1. full_workflow -> KILLED
    # 2. business_action -> coupled timeout on modal-gated viewCartLink.click()
    # 3. destination-routed business_action -> fails on expect(...).toContainText('Blue Top') -> genuine KILLED!
    with patch("validators.action_ablation.subprocess.run") as mock_run:
        mock_run.side_effect = [
            _Proc(1, "Error: expect(page).toHaveURL(/\\/view_cart/i) failed"),
            _Proc(1, "Error: locator.click: Test timeout of 15000ms exceeded."),
            _Proc(1, "Error: expect(storePage.itemCell).toContainText('Blue Top') failed"),
        ]
        res = run_action_ablation(spec_file, pom_file, normal_passed=True)
        assert res["verdict"] == "KILLED"
        assert res["modes"]["full_workflow"]["verdict"] == "KILLED"
        assert res["modes"]["business_action"]["verdict"] == "KILLED"
        assert res["modes"]["business_action"]["workflow_related_failure"] is True
        assert res["modes"]["business_action"]["infra_error_excluded"] is False
        assert mock_run.call_count == 3


def test_ablation_report_evidence_path_linked_in_verdict(tmp_path: Path):
    from engine.verdict import CheckResult, aggregate_verdict

    exec_p = tmp_path / "execution.json"
    ab_p = tmp_path / "ablation_report.json"
    exec_p.write_text("{}", encoding="utf-8")
    ab_p.write_text("{}", encoding="utf-8")
    rec = CheckResult(
        suite="core",
        check_id="https://example.com",
        outcome="PASSED",
        tests_executed=1,
        assertions_executed=2,
        evidence_paths=[str(exec_p), str(ab_p)],
    )
    verdict = aggregate_verdict("run-123", {"core": ["https://example.com"]}, [rec], tmp_path)
    v_dict = verdict.model_dump() if hasattr(verdict, "model_dump") else verdict
    assert v_dict["exit_code"] == 0
    ev = v_dict["outcomes_by_suite"]["core"][0]["evidence_paths"]
    assert any(p.endswith("execution.json") for p in ev)
    assert any(p.endswith("ablation_report.json") for p in ev)
    assert v_dict["outcomes_by_suite"]["core"][0]["assertions_executed"] == 2


def test_unnamed_table_first_row_cells_rejected_in_favor_of_data_row_entity_and_quantity(tmp_path: Path):
    s0 = (
        "Page URL: https://example.com/shop\n- main:\n  - generic:\n"
        "    - paragraph: Linen Shirt\n    - generic [cursor=pointer]: Add to cart\n"
        "  - link \"View Cart\" [ref=e2]\n"
    )
    s1 = (
        "Page URL: https://example.com/view_cart\n"
        "- main:\n"
        "  - table [ref=e50]:\n"
        "    - rowgroup [ref=e51]:\n"
        "      - row [ref=e52]:\n"
        "        - cell \"Item\" [ref=e53]\n"
        "        - cell \"Description\" [ref=e54]\n"
        "        - cell \"Price\" [ref=e55]\n"
        "        - cell \"Quantity\" [ref=e56]\n"
        "        - cell \"Total\" [ref=e57]\n"
        "    - rowgroup [ref=e59]:\n"
        "      - row [ref=e60]:\n"
        "        - cell [ref=e61]:\n"
        "          - link \"Linen Shirt\" [ref=e66]\n"
        "        - cell [ref=e68]:\n"
        "          - paragraph: Rs. 650\n"
        "        - cell [ref=e70]:\n"
        "          - button \"1\" [ref=e71]\n"
        "        - cell [ref=e72]:\n"
        "          - paragraph: Rs. 650\n"
    )
    trace = {
        "status": "observed",
        "initial_snapshot": s0,
        "snapshots": [s0, s1],
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {"role": "generic", "name": "Add to cart", "container_anchor_text": "Linen Shirt"},
                "before_url": "https://example.com/shop",
                "after_url": "https://example.com/shop",
                "before_snapshot": s0,
                "after_snapshot": s0,
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "link", "name": "View Cart"},
                "before_url": "https://example.com/shop",
                "after_url": "https://example.com/view_cart",
                "before_snapshot": s0,
                "after_snapshot": s1,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/shop",
        class_name="ShopPage",
        test_title="FR-4: Add item to cart, open cart, verify exact product name and quantity.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Open cart and verify exact product name and quantity.", "assertion_required": True}],
        base_url="https://example.com/shop",
    )
    pom_path = tmp_path / "pages" / "shopPage.ts"
    spec_path = tmp_path / "tests" / "shop.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert 'toContainText("Linen Shirt")' in spec_code
    assert 'toContainText("1")' in spec_code
    assert 'toContainText("Quantity")' not in spec_code
    assert 'toHaveText("Quantity")' not in spec_code


def test_stray_wait_after_all_milestones_satisfied_steers_cleanly_to_finish():
    import asyncio
    from agents.explorer_v2.runner import FlowExplorerV2Runner
    from tests.test_explorer_v2 import _FakeMCP

    snap0 = """Page URL: https://example.com/tasks
- main:
  - textbox "New Task" [ref=e1]
"""
    snap1 = """Page URL: https://example.com/tasks
- main:
  - textbox "New Task" [ref=e1]
  - list:
    - listitem:
      - text: Ship Milestone
      - button "Delete" [ref=e2]
"""
    snap2 = """Page URL: https://example.com/tasks
- main:
  - textbox "New Task" [ref=e1]
"""
    mcp = _FakeMCP([snap0, snap1, snap2])
    prompts: list[str] = []
    decs = iter([
        {"action": "type", "target_id": 0, "text": "Ship Milestone", "submit": True, "reason": "Create task"},
        {"action": "click", "target_id": 1, "reason": "Delete task"},
        # All milestones are now satisfied with execution evidence; stray wait should steer to finish!
        {"action": "wait", "wait_seconds": 2.0, "reason": "Wait for page to settle after delete"},
        {
            "action": "finish",
            "goal_achieved": True,
            "is_request_satisfied": True,
            "success": True,
            "reason": "All milestones verified",
        },
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts.append(prompt)
        return next(decs)

    obs = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/tasks", decision_fn=_dec).run(
            "https://example.com/tasks",
            "Create a task named 'Ship Milestone', delete the task, and verify it no longer exists.",
        )
    )
    assert obs["status"] == "observed"
    assert any('"all_milestones_satisfied": true' in p for p in prompts)
    assert any("ALL_MILESTONES_SATISFIED_FINISH_NOW" in p for p in prompts)
    assert len([c for c in mcp.calls if c[0] == "browser_wait_for"]) == 0


def test_interleaved_url_checkpoint_and_concrete_entity_anchor_binding(tmp_path: Path):
    s0 = "Page URL: https://example.com/items\n- main:\n  - textbox \"Search\" [ref=e1]\n  - button \"Go\" [ref=e2]\n"
    s1 = (
        "Page URL: https://example.com/items?search=Widget\n- main:\n"
        "  - generic:\n    - paragraph: Brass Widget\n    - generic [cursor=pointer]: Add to cart\n"
        "  - link \"View Cart\" [ref=e5]\n"
    )
    s2 = (
        "Page URL: https://example.com/view_cart\n- main:\n"
        "  - table:\n"
        "    - rowgroup:\n      - row:\n        - cell \"Item\"\n        - cell \"Quantity\"\n"
        "    - rowgroup:\n      - row:\n        - cell:\n          - link \"Brass Widget\"\n        - cell:\n          - button \"1\"\n"
    )
    trace = {
        "status": "observed",
        "initial_snapshot": s0,
        "snapshots": [s0, s0, s1, s1, s2],
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "Widget",
                "target": {"role": "textbox", "name": "Search"},
                "before_url": "https://example.com/items",
                "after_url": "https://example.com/items",
                "before_snapshot": s0,
                "after_snapshot": s0,
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Go"},
                "before_url": "https://example.com/items",
                "after_url": "https://example.com/items?search=Widget",
                "before_snapshot": s0,
                "after_snapshot": s1,
            },
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "generic", "name": "Add to cart", "container_anchor_text": "Brass Widget"},
                "before_url": "https://example.com/items?search=Widget",
                "after_url": "https://example.com/items?search=Widget",
                "before_snapshot": s1,
                "after_snapshot": s1,
            },
            {
                "sequence": 3,
                "action": "click",
                "target": {"role": "link", "name": "View Cart"},
                "before_url": "https://example.com/items?search=Widget",
                "after_url": "https://example.com/view_cart",
                "before_snapshot": s1,
                "after_snapshot": s2,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/items",
        class_name="ItemsPage",
        test_title="FR-5: Search for 'Widget', add item to cart, open cart, verify exact product name and quantity.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Search for 'Widget', open cart, verify exact product name and quantity.", "assertion_required": True}],
        base_url="https://example.com/items",
    )
    pom_path = tmp_path / "pages" / "itemsPage.ts"
    spec_path = tmp_path / "tests" / "items.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")

    # Interleaved URL checkpoint emitted between search step and add/cart step
    assert "executeStep1()" in spec_code
    assert "executeStep2()" in spec_code
    assert r"toHaveURL(/\/items\?search=Widget/i)" in spec_code
    assert spec_code.index("executeStep1()") < spec_code.index(r"toHaveURL(/\/items\?search=Widget/i)") < spec_code.index("executeStep2()")
    # Prefers concrete clicked item anchor ("Brass Widget") over broader search keyword ("Widget")
    assert 'toContainText("Brass Widget")' in spec_code
    assert 'toContainText("1")' in spec_code


def test_reload_action_with_persistence_baseline_compiles_cleanly(tmp_path):
    """Pass 3 Step 0: reload actions carrying persistence_baseline metadata must compile without raising IRCompilationError."""
    s0 = (
        "- main:\n"
        "  - heading \"Catalog\" [ref=e1]\n"
        "  - link \"Items\" [ref=e2]\n"
    )
    s1 = (
        "- main:\n"
        "  - heading \"Items\" [ref=e10]\n"
        "  - generic \"Result Ready\" [ref=e11]\n"
    )
    trace = {
        "status": "observed",
        "entry_url": "https://example.com",
        "final_url": "https://example.com/items",
        "initial_snapshot": s0,
        "final_snapshot": s1,
        "actions": [
            {
                "sequence": 1,
                "action": "reload",
                "target": {"role": "document", "name": "https://example.com"},
                "before_url": "https://example.com",
                "after_url": "https://example.com",
                "persistence_baseline": [{"role": "heading", "name": "Catalog"}],
            },
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "link", "name": "Items"},
                "before_url": "https://example.com",
                "after_url": "https://example.com/items",
                "before_snapshot": s0,
                "after_snapshot": s1,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com",
        class_name="CatalogPage",
        test_title="FR-6: Navigate to Items after reload recovery.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Navigate to Items and verify page loads.", "assertion_required": True}],
        base_url="https://example.com",
    )
    pom_path = tmp_path / "pages" / "catalogPage.ts"
    spec_path = tmp_path / "tests" / "catalog.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert r"toHaveURL(/\/items/i)" in spec_code

