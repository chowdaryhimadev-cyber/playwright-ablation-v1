"""Milestone 2 acceptance tests: negative/absence assertions, inline intermediate checkpoints, challenger_m1 fixes, and baseURL portability."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from schemas.test_plan_ir import (
    ActionKind,
    ActionStepIR,
    AssertionIR,
    AssertionKind,
    ContainerScopeIR,
    LocatorChainIR,
    MatchMode,
    PomMethodIR,
    ProvenanceTag,
    SpecCallIR,
    TestPlanIR,
)
from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files

REPO_ROOT = Path(__file__).resolve().parents[1]


def _validate_ast(pom_path: Path, spec_path: Path) -> None:
    res = subprocess.run(
        ["node", str(REPO_ROOT / "validators" / "ast_validator.js"), str(pom_path), str(spec_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"ast_validator.js failed:\n{res.stdout}\n{res.stderr}"


def test_m2_generic_invoice_table_absence_inline_counter_and_combobox_value(tmp_path: Path):
    """Invoice-like table flow emits negative/absence assertions for filtered rows, inline counter/checkbox check, and combobox toHaveValue."""
    snap_initial = (
        '- main:\n'
        '  - textbox "Vendor Filter" [ref=e1]\n'
        '  - combobox "Status Filter" [ref=e2]\n'
        '  - status "0 selected" [ref=e3]\n'
        '  - table "Invoices":\n'
        '    - row "Invoice Vendor Amount Status":\n'
        '      - columnheader "Invoice"\n'
        '      - columnheader "Vendor"\n'
        '      - columnheader "Amount"\n'
        '      - columnheader "Status"\n'
        '    - row "INV-101 Contoso 150 Paid":\n'
        '      - cell "INV-101"\n'
        '      - cell "Contoso"\n'
        '      - cell "150"\n'
        '      - cell "Paid"\n'
        '    - row "INV-102 Northstar 420 Pending":\n'
        '      - checkbox "Select row" [ref=e4]\n'
        '      - cell "INV-102"\n'
        '      - cell "Northstar"\n'
        '      - cell "420"\n'
        '      - cell "Pending"\n'
        '    - row "INV-103 Fabrikam 280 Draft":\n'
        '      - cell "INV-103"\n'
        '      - cell "Fabrikam"\n'
        '      - cell "280"\n'
        '      - cell "Draft"'
    )
    snap_after_vendor = (
        '- main:\n'
        '  - textbox "Vendor Filter" [ref=e1]\n'
        '  - combobox "Status Filter" [ref=e2]\n'
        '  - status "0 selected" [ref=e3]\n'
        '  - table "Invoices":\n'
        '    - row "Invoice Vendor Amount Status":\n'
        '      - columnheader "Invoice"\n'
        '      - columnheader "Vendor"\n'
        '      - columnheader "Amount"\n'
        '      - columnheader "Status"\n'
        '    - row "INV-102 Northstar 420 Pending":\n'
        '      - checkbox "Select row" [ref=e4]\n'
        '      - cell "INV-102"\n'
        '      - cell "Northstar"\n'
        '      - cell "420"\n'
        '      - cell "Pending"'
    )
    snap_after_check = (
        '- main:\n'
        '  - textbox "Vendor Filter" [ref=e1]\n'
        '  - combobox "Status Filter" [ref=e2]\n'
        '  - status "1 selected" [ref=e3]\n'
        '  - button "Approve Selected" [ref=e5]\n'
        '  - table "Invoices":\n'
        '    - row "INV-102 Northstar 420 Pending":\n'
        '      - checkbox "Select row" [checked] [ref=e4]\n'
        '      - cell "INV-102"\n'
        '      - cell "Northstar"\n'
        '      - cell "420"\n'
        '      - cell "Pending"'
    )
    snap_after_approve = (
        '- main:\n'
        '  - textbox "Vendor Filter" [ref=e1]\n'
        '  - combobox "Status Filter" [ref=e2]\n'
        '  - status "0 selected" [ref=e3]\n'
        '  - table "Invoices":\n'
        '    - row "INV-102 Northstar 420 Approved":\n'
        '      - checkbox "Select row" [ref=e4]\n'
        '      - cell "INV-102"\n'
        '      - cell "Northstar"\n'
        '      - cell "420"\n'
        '      - cell "Approved"'
    )
    snap_after_status_filter = snap_after_approve

    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_initial,
        "snapshots": [snap_after_vendor, snap_after_check, snap_after_approve, snap_after_status_filter],
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "type",
                "value": "Northstar",
                "target": {"role": "textbox", "name": "Vendor Filter", "observed_index": 0},
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_initial,
                "after_snapshot": snap_after_vendor,
            },
            {
                "sequence": 1,
                "step_index": 1,
                "action": "click",
                "target": {
                    "role": "checkbox",
                    "name": "Select row",
                    "observed_index": 0,
                    "container_role": "row",
                    "container_anchor_text": "INV-102 Northstar 420 Pending",
                },
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_after_vendor,
                "after_snapshot": snap_after_check,
                "before_control_states": [
                    {"key": "cb_inv102", "role": "checkbox", "accessible_name": "Select row", "checked": False, "visible": True, "container_role": "row", "container_name": "INV-102 Northstar 420 Pending"}
                ],
                "after_control_states": [
                    {"key": "cb_inv102", "role": "checkbox", "accessible_name": "Select row", "checked": True, "visible": True, "container_role": "row", "container_name": "INV-102 Northstar 420 Pending"}
                ],
            },
            {
                "sequence": 2,
                "step_index": 2,
                "action": "click",
                "target": {"role": "button", "name": "Approve Selected", "observed_index": 0},
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_after_check,
                "after_snapshot": snap_after_approve,
                "before_control_states": [
                    {"key": "cb_inv102", "role": "checkbox", "accessible_name": "Select row", "checked": True, "visible": True, "container_role": "row", "container_name": "INV-102 Northstar 420 Pending"}
                ],
                "after_control_states": [
                    {"key": "cb_inv102", "role": "checkbox", "accessible_name": "Select row", "checked": False, "visible": True, "container_role": "row", "container_name": "INV-102 Northstar 420 Approved"}
                ],
            },
            {
                "sequence": 3,
                "step_index": 3,
                "action": "select",
                "option_value": "approved",
                "target": {"role": "combobox", "name": "Status Filter", "observed_index": 0},
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_after_approve,
                "after_snapshot": snap_after_status_filter,
                "before_control_states": [
                    {"key": "status_filter", "role": "combobox", "accessible_name": "Status Filter", "dom_value": "all", "selected_label": "All", "visible": True}
                ],
                "after_control_states": [
                    {"key": "status_filter", "role": "combobox", "accessible_name": "Status Filter", "dom_value": "approved", "selected_label": "Approved", "visible": True}
                ],
            },
        ],
    }

    plan = compile_trace_to_test_plan_ir(
        module_name="invoices",
        class_name="InvoicesPage",
        test_title="Filter, select, approve, and filter invoices",
        compact_trace=compact_trace,
        workflow_outcomes=[
            {"outcome_id": "O1", "requested": "Filter Northstar, select INV-102, approve it, and filter Status Filter to Approved."}
        ],
        base_url="https://app.example.test/invoices",
    )

    pom_path = tmp_path / "pages" / "InvoicesPage.ts"
    spec_path = tmp_path / "tests" / "invoices.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    spec_text = spec_path.read_text(encoding="utf-8")
    pom_text = pom_path.read_text(encoding="utf-8")

    # 1. Negative/absence assertions for filtered-out rows INV-101 and INV-103
    assert "INV-101" in pom_text or "INV-101" in spec_text
    assert "INV-103" in pom_text or "INV-103" in spec_text
    assert ".not.toBeVisible()" in spec_text or ".toBeHidden()" in spec_text

    # 2. Inline status counter ("1 selected") or checkbox assertion (toBeChecked) before Approve resets it
    assert "1 selected" in spec_text or ".toBeChecked()" in spec_text

    # 3. Combobox Status Filter toHaveValue("approved")
    assert 'statusFilterCombobox).toHaveValue("approved")' in spec_text

    _validate_ast(pom_path, spec_path)


def test_m2_generic_ticket_queue_inline_intermediate_checkpoint_before_overwrite(tmp_path: Path):
    """Inline checkpoint emits right after Assign (executeStepN) BEFORE Confirm Resolve overwrites status text and hides row."""
    snap_0 = (
        '- main:\n'
        '  - combobox "Queue Filter" [ref=e1]\n'
        '  - status "Queue ready" [ref=e2]\n'
        '  - table "Tickets":\n'
        '    - row "TKT-201 Unassigned":\n'
        '      - cell "TKT-201"\n'
        '      - cell "Unassigned"\n'
        '      - button "Assign to Me" [ref=e3]\n'
        '    - row "TKT-203 Assigned":\n'
        '      - cell "TKT-203"\n'
        '      - cell "Assigned"'
    )
    snap_1 = (
        '- main:\n'
        '  - combobox "Queue Filter" [ref=e1]\n'
        '  - status "Showing unassigned" [ref=e2]\n'
        '  - table "Tickets":\n'
        '    - row "TKT-201 Unassigned":\n'
        '      - cell "TKT-201"\n'
        '      - cell "Unassigned"\n'
        '      - button "Assign to Me" [ref=e3]'
    )
    snap_2 = (
        '- main:\n'
        '  - combobox "Queue Filter" [ref=e1]\n'
        '  - status "Assigned TKT-201 to Me" [ref=e2]\n'
        '  - table "Tickets":\n'
        '    - row "TKT-201 Assigned":\n'
        '      - cell "TKT-201"\n'
        '      - cell "Assigned"\n'
        '      - button "Resolve" [ref=e4]'
    )
    snap_3 = (
        '- main:\n'
        '  - combobox "Queue Filter" [ref=e1]\n'
        '  - status "Assigned TKT-201 to Me" [ref=e2]\n'
        '  - dialog "Confirm Resolution":\n'
        '    - button "Confirm Resolve" [ref=e5]'
    )
    snap_4 = (
        '- main:\n'
        '  - combobox "Queue Filter" [ref=e1]\n'
        '  - status "Resolved TKT-201" [ref=e2]\n'
        '  - table "Tickets"'
    )

    compact_trace = {
        "status": "observed",
        "initial_snapshot": snap_0,
        "snapshots": [snap_1, snap_2, snap_3, snap_4],
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "select",
                "option_value": "unassigned",
                "target": {"role": "combobox", "name": "Queue Filter", "observed_index": 0},
                "before_url": "https://app.example.test/tickets",
                "after_url": "https://app.example.test/tickets",
                "before_snapshot": snap_0,
                "after_snapshot": snap_1,
                "before_control_states": [
                    {"key": "q_filter", "role": "combobox", "accessible_name": "Queue Filter", "dom_value": "all", "selected_label": "All", "visible": True}
                ],
                "after_control_states": [
                    {"key": "q_filter", "role": "combobox", "accessible_name": "Queue Filter", "dom_value": "unassigned", "selected_label": "Unassigned", "visible": True}
                ],
            },
            {
                "sequence": 1,
                "step_index": 1,
                "action": "click",
                "target": {"role": "button", "name": "Assign to Me", "observed_index": 0},
                "before_url": "https://app.example.test/tickets",
                "after_url": "https://app.example.test/tickets",
                "before_snapshot": snap_1,
                "after_snapshot": snap_2,
                "rendered_text_delta": {"removed": ["Unassigned"], "added": ["Assigned TKT-201 to Me"]},
            },
            {
                "sequence": 2,
                "step_index": 2,
                "action": "click",
                "target": {"role": "button", "name": "Resolve", "observed_index": 0},
                "before_url": "https://app.example.test/tickets",
                "after_url": "https://app.example.test/tickets",
                "before_snapshot": snap_2,
                "after_snapshot": snap_3,
            },
            {
                "sequence": 3,
                "step_index": 3,
                "action": "click",
                "target": {"role": "button", "name": "Confirm Resolve", "observed_index": 0},
                "before_url": "https://app.example.test/tickets",
                "after_url": "https://app.example.test/tickets",
                "before_snapshot": snap_3,
                "after_snapshot": snap_4,
                "rendered_text_delta": {"removed": ["Assigned TKT-201 to Me"], "added": ["Resolved TKT-201"]},
            },
        ],
    }

    plan = compile_trace_to_test_plan_ir(
        module_name="tickets",
        class_name="TicketsPage",
        test_title="Assign and resolve ticket",
        compact_trace=compact_trace,
        workflow_outcomes=[
            {"outcome_id": "O1", "requested": "Filter unassigned, assign TKT-201, and resolve TKT-201."}
        ],
        base_url="https://app.example.test/tickets",
    )

    assert len(plan.methods) >= 2, "Expected executeWorkflow split into executeStepN methods for inline checkpoint"
    method_by_name = {m.method_name: m for m in plan.methods}
    assign_call_idx = None
    confirm_call_idx = None
    inline_assign_assert_idx = None
    for idx_call, call in enumerate(plan.spec_flow):
        if call.step_type == "pom_call" and call.pom_method:
            props = [s.target_property for s in method_by_name[call.pom_method].steps]
            if "assignToMeButton" in props:
                assign_call_idx = idx_call
            if "confirmResolveButton" in props:
                confirm_call_idx = idx_call
        elif call.step_type == "assertion" and call.assertion:
            ev = (call.assertion.expected_value or "") + " " + (call.assertion.description or "")
            if "Assigned TKT-201 to Me" in ev or "Assigned" in ev:
                if inline_assign_assert_idx is None:
                    inline_assign_assert_idx = idx_call

    assert assign_call_idx is not None
    assert confirm_call_idx is not None
    assert inline_assign_assert_idx is not None
    assert assign_call_idx < inline_assign_assert_idx < confirm_call_idx, (
        f"Expected inline assignment checkpoint between Assign ({assign_call_idx}) and Confirm Resolve ({confirm_call_idx}); got {inline_assign_assert_idx}"
    )

    pom_path = tmp_path / "pages" / "TicketsPage.ts"
    spec_path = tmp_path / "tests" / "tickets.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    _validate_ast(pom_path, spec_path)


def test_m2_challenger_m1_dialog_atomic_pairing_and_multi_combobox_identity(tmp_path: Path):
    """challenger_m1 fixes: (a) HANDLE_DIALOG + CLICK never split across executeStepN; (b) empty before_control_states on 2nd combobox matches by identity."""
    # Case (a): HANDLE_DIALOG + triggering CLICK stay in the same executeStepN method even with interleaved splits
    snap_a = '- main:\n  - textbox "Item Name" [ref=e1]\n  - button "Save" [ref=e2]\n  - button "Delete Item" [ref=e3]'
    snap_b = '- main:\n  - row "Item Alpha" [ref=e4]\n  - button "Delete Item" [ref=e3]'
    snap_c = '- main:\n  - status "Deleted" [ref=e5]'
    dialog_trace = {
        "status": "observed",
        "initial_snapshot": snap_a,
        "snapshots": [snap_b, snap_b, snap_c],
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "type",
                "value": "Item Alpha",
                "submit": True,
                "target": {"role": "textbox", "name": "Item Name", "observed_index": 0},
                "before_url": "https://app.example.test/items",
                "after_url": "https://app.example.test/items",
                "before_snapshot": snap_a,
                "after_snapshot": snap_b,
            },
            {
                "sequence": 1,
                "step_index": 1,
                "action": "click",
                "target": {"role": "button", "name": "Delete Item", "observed_index": 0},
                "before_url": "https://app.example.test/items",
                "after_url": "https://app.example.test/items",
                "before_snapshot": snap_b,
                "after_snapshot": snap_b,
            },
            {
                "sequence": 2,
                "step_index": 2,
                "action": "handle_dialog",
                "dialog_action": "accept",
                "target": {"role": "document", "name": "https://app.example.test/items"},
                "before_url": "https://app.example.test/items",
                "after_url": "https://app.example.test/items/done",
                "before_snapshot": snap_b,
                "after_snapshot": snap_c,
                "dialog_events": [{"dialog_type": "confirm", "message": "Delete Item Alpha?", "handled": True, "action": "accept"}],
            },
        ],
    }
    dlg_plan = compile_trace_to_test_plan_ir(
        module_name="items",
        class_name="ItemsPage",
        test_title="Create and delete item with confirm dialog",
        compact_trace=dialog_trace,
        base_url="https://app.example.test/items",
    )
    for m in dlg_plan.methods:
        for i, st in enumerate(m.steps):
            if st.kind == ActionKind.HANDLE_DIALOG:
                assert i + 1 < len(m.steps), f"HANDLE_DIALOG orphaned at end of method {m.method_name}"
                assert m.steps[i + 1].kind in (ActionKind.CLICK, ActionKind.DBLCLICK)

    # Case (b): Multi-combobox with before_control_states=[] on second combobox
    combo_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "select",
                "option_value": "high",
                "target": {"role": "combobox", "name": "Priority", "observed_index": 0},
                "before_url": "https://app.example.test/form",
                "after_url": "https://app.example.test/form",
                "before_control_states": [
                    {"key": "priority", "role": "combobox", "accessible_name": "Priority", "dom_value": "low", "selected_label": "Low"},
                    {"key": "category", "role": "combobox", "accessible_name": "Category", "dom_value": "general", "selected_label": "General"},
                ],
                "after_control_states": [
                    {"key": "priority", "role": "combobox", "accessible_name": "Priority", "dom_value": "high", "selected_label": "High"},
                    {"key": "category", "role": "combobox", "accessible_name": "Category", "dom_value": "general", "selected_label": "General"},
                ],
            },
            {
                "sequence": 1,
                "step_index": 1,
                "action": "select",
                "option_value": "billing",
                "target": {"role": "combobox", "name": "Category", "observed_index": 0},
                "before_url": "https://app.example.test/form",
                "after_url": "https://app.example.test/form",
                "before_control_states": [],
                "after_control_states": [
                    {"key": "priority", "role": "combobox", "accessible_name": "Priority", "dom_value": "high", "selected_label": "High"},
                    {"key": "category", "role": "combobox", "accessible_name": "Category", "dom_value": "billing", "selected_label": "Billing"},
                ],
            },
        ],
    }
    combo_plan = compile_trace_to_test_plan_ir(
        module_name="form",
        class_name="FormPage",
        test_title="Select priority and category",
        compact_trace=combo_trace,
        base_url="https://app.example.test/form",
    )
    val_assertions = {
        c.assertion.target_property: c.assertion.expected_value
        for c in combo_plan.spec_flow
        if c.assertion and c.assertion.kind == AssertionKind.TO_HAVE_VALUE
    }
    assert val_assertions.get("categoryCombobox") == "billing", f"Cross-contaminated combobox assertion: {val_assertions}"
    assert val_assertions.get("priorityCombobox") == "high", f"Missing priority assertion: {val_assertions}"


def test_m2_cross_origin_base_url_portability_and_to_have_count_max_manifest(tmp_path: Path):
    """Compiled spec uses relative page.goto / toHaveURL paths (zero origin lock-in) and to_have_count_max emits awaited expect.poll."""
    # 1. Cross-origin baseURL portability via compile_trace_to_test_plan_ir + emit_test_plan_to_files
    trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "click",
                "target": {"role": "link", "name": "Cart", "observed_index": 0},
                "before_url": "https://origin-a.test/shop",
                "after_url": "https://origin-a.test/shop/cart?tab=items",
                "before_snapshot": '- main:\n  - link "Cart" [ref=e1]',
                "after_snapshot": '- main:\n  - heading "Your Cart" [ref=e2]',
            }
        ],
        "ablation_feedback": {
            "differential_witnesses": [
                {
                    "kind": "to_have_url",
                    "description": "Verify navigated to cart",
                    "expected_value": "https://origin-a.test/shop/cart?tab=items",
                    "step_index": 0,
                }
            ]
        },
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="shop",
        class_name="ShopPage",
        test_title="Navigate to cart",
        compact_trace=trace,
        base_url="https://origin-a.test/shop",
    )
    assert plan.base_url_fallback == "/shop"
    goto_calls = [c for c in plan.spec_flow if c.step_type == "goto"]
    assert goto_calls and goto_calls[0].url_path == "/shop"

    pom_path = tmp_path / "pages" / "ShopPage.ts"
    spec_path = tmp_path / "tests" / "shop.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    spec_text = spec_path.read_text(encoding="utf-8")
    pom_text = pom_path.read_text(encoding="utf-8")

    assert "origin-a.test" not in spec_text
    assert "origin-a.test" not in pom_text
    assert 'page.goto("/shop")' in spec_text
    assert "toHaveURL(" in spec_text
    _validate_ast(pom_path, spec_path)

    # 2. TO_HAVE_COUNT_MAX emits await expect.poll(...) and passes ast_validator.js + assertion_manifest.js
    count_plan = TestPlanIR(
        module_name="items",
        pom_class_name="ItemsPage",
        pom_instance_name="itemsPage",
        test_title="Filter reduces row count",
        base_url_fallback="/items",
        locators=[
            LocatorChainIR(property_name="filterBtn", role="button", match_mode=MatchMode.EXACT, value="Filter"),
            LocatorChainIR(
                property_name="filteredRow",
                role="row",
                match_mode=MatchMode.NONE,
                container=ContainerScopeIR(role="main", match_mode=MatchMode.NONE),
            ),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=[],
                steps=[ActionStepIR(kind=ActionKind.CLICK, target_property="filterBtn")],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="/items"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.STATE_TRANSITION,
                    description="Verify row count reduced to <= 1",
                    kind=AssertionKind.TO_HAVE_COUNT_MAX,
                    target_property="filteredRow",
                    max_count=1,
                ),
            ),
        ],
    )
    cnt_pom = tmp_path / "pages" / "ItemsPage.ts"
    cnt_spec = tmp_path / "tests" / "items.spec.ts"
    emit_test_plan_to_files(count_plan, str(cnt_pom), str(cnt_spec))
    cnt_spec_text = cnt_spec.read_text(encoding="utf-8")
    assert "await expect.poll(async () => await itemsPage.filteredRow.count()).toBeLessThanOrEqual(1);" in cnt_spec_text
    _validate_ast(cnt_pom, cnt_spec)

    manifest_res = subprocess.run(
        ["node", str(REPO_ROOT / "validators" / "assertion_manifest.js")],
        cwd=str(REPO_ROOT),
        input=cnt_spec_text,
        capture_output=True,
        text=True,
        check=False,
    )
    assert manifest_res.returncode == 0, f"assertion_manifest.js failed: {manifest_res.stderr}"
    manifest = json.loads(manifest_res.stdout)
    assert manifest["quality_passed"] is True
    assert manifest["tests"][0]["assertions"][0]["awaited"] is True


def test_m2_non_live_transient_mutation_does_not_emit_live_region_checkpoint(tmp_path: Path):
    """Non-live-region transient_mutations (role='', is_live_region=False) must NOT emit live-region getByText checkpoints."""
    from utils.ir_compiler import _extract_live_region_texts

    # Unit check on _extract_live_region_texts
    extracted = _extract_live_region_texts(
        "",
        [
            {
                "role": "",
                "aria_live": "",
                "text": "INV-102 Aperture Cloud $3,450 Pending Approve",
                "is_live_region": False,
                "kind": "added",
            },
            {
                "role": "",
                "aria_live": "off",
                "text": "Non-live off text",
                "is_live_region": False,
                "kind": "added",
            },
            {
                "role": "",
                "aria_live": "polite",
                "text": "Saved 1 item",
                "is_live_region": False,
                "kind": "added",
            },
        ],
    )
    assert extracted == [("status", "Saved 1 item")]

    snap_0 = (
        '- main:\n'
        '  - textbox "Filter vendor" [ref=e5]\n'
        '  - table:\n'
        '    - row "INV-101 Northwind $1,200 Pending Approve":\n'
        '      - cell "INV-101"\n'
        '      - cell "Pending"\n'
        '    - row "INV-102 Aperture Cloud $3,450 Pending Approve":\n'
        '      - cell "INV-102"\n'
        '      - cell "Pending"\n'
        '      - button "Approve" [ref=e35]'
    )
    snap_1 = (
        '- main:\n'
        '  - textbox "Filter vendor" [ref=e5]:\n'
        '    - text: Aperture\n'
        '  - table:\n'
        '    - row "INV-102 Aperture Cloud $3,450 Pending Approve":\n'
        '      - cell "INV-102"\n'
        '      - cell "Pending"\n'
        '      - button "Approve" [ref=e53]'
    )
    snap_2 = (
        '- main:\n'
        '  - textbox "Filter vendor" [ref=e5]:\n'
        '    - text: Aperture\n'
        '  - table:\n'
        '    - row "INV-102 Aperture Cloud $3,450 Approved Approve":\n'
        '      - cell "INV-102"\n'
        '      - cell "Approved"\n'
        '      - button "Approve" [disabled] [ref=e62]'
    )

    trace = {
        "status": "observed",
        "initial_snapshot": snap_0,
        "snapshots": [snap_1, snap_2],
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "type",
                "value": "Aperture",
                "target": {"role": "textbox", "name": "Filter vendor", "observed_index": 0},
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_0,
                "after_snapshot": snap_1,
                "transient_mutations": [
                    {
                        "role": "",
                        "aria_live": "",
                        "text": "INV-102 Aperture Cloud $3,450 Pending Approve",
                        "is_live_region": False,
                        "kind": "added",
                    }
                ],
            },
            {
                "sequence": 1,
                "step_index": 1,
                "action": "click",
                "target": {"role": "button", "name": "Approve", "observed_index": 0},
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_1,
                "after_snapshot": snap_2,
                "transient_mutations": [
                    {
                        "role": "",
                        "aria_live": "",
                        "text": "INV-102 Aperture Cloud $3,450 Approved Approve",
                        "is_live_region": False,
                        "kind": "added",
                    }
                ],
            },
        ],
    }

    plan = compile_trace_to_test_plan_ir(
        module_name="invoices_nonlive",
        class_name="InvoicesNonlivePage",
        test_title="Filter and approve invoice without bogus live-region text assertions",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Filter Aperture and click Approve"}],
        base_url="https://app.example.test/invoices",
    )
    pom_path = tmp_path / "pages" / "InvoicesNonlivePage.ts"
    spec_path = tmp_path / "tests" / "invoices_nonlive.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    spec_text = spec_path.read_text(encoding="utf-8")

    assert 'getByText("INV-102 Aperture Cloud $3,450 Pending Approve")' not in pom_text
    assert 'getByText("INV-102 Aperture Cloud $3,450 Approved Approve")' not in pom_text
    assert "INV-102 Aperture Cloud $3,450 Pending Approve" not in spec_text
    _validate_ast(pom_path, spec_path)


def test_m2_select_option_selected_transition_does_not_emit_option_strict_mode_assertion(tmp_path: Path):
    """<select> ARIA snapshot with multiple options transitioning [selected] must NOT emit getByRole('option') + not.toHaveText."""
    snap_before = (
        '- main:\n'
        '  - heading "Invoice Queue" [level=1]\n'
        '  - combobox "Status filter" [ref=e6]:\n'
        '    - option "All" [selected]\n'
        '    - option "Pending"\n'
        '    - option "Approved"\n'
        '  - table:\n'
        '    - row "INV-102 Aperture Cloud $3,450 Approved":\n'
        '      - cell "INV-102"\n'
        '      - cell "Approved"'
    )
    snap_after = (
        '- main:\n'
        '  - heading "Invoice Queue" [level=1]\n'
        '  - combobox "Status filter" [ref=e6]:\n'
        '    - option "All"\n'
        '    - option "Pending"\n'
        '    - option "Approved" [selected]\n'
        '  - table:\n'
        '    - row "INV-102 Aperture Cloud $3,450 Approved":\n'
        '      - cell "INV-102"\n'
        '      - cell "Approved"'
    )

    trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_after],
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "select",
                "option_value": "Approved",
                "target": {"role": "combobox", "name": "Status filter", "observed_index": 0},
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "before_control_states": [
                    {
                        "key": "Status filter",
                        "tag": "select",
                        "role": "combobox",
                        "accessible_name": "Status filter",
                        "dom_value": "all",
                        "selected_label": "All",
                        "visible": True,
                    }
                ],
                "after_control_states": [
                    {
                        "key": "Status filter",
                        "tag": "select",
                        "role": "combobox",
                        "accessible_name": "Status filter",
                        "dom_value": "approved",
                        "selected_label": "Approved",
                        "visible": True,
                    }
                ],
            }
        ],
    }

    plan = compile_trace_to_test_plan_ir(
        module_name="status_filter",
        class_name="StatusFilterPage",
        test_title="Filter status to Approved",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Filter status to Approved"}],
        base_url="https://app.example.test/invoices",
    )
    pom_path = tmp_path / "pages" / "StatusFilterPage.ts"
    spec_path = tmp_path / "tests" / "status_filter.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    spec_text = spec_path.read_text(encoding="utf-8")

    assert 'getByRole("option")' not in pom_text
    assert 'not.toHaveText("All")' not in spec_text
    assert 'toHaveValue("approved")' in spec_text
    _validate_ast(pom_path, spec_path)


def test_m2_multicell_row_container_name_uses_single_cell_anchor_for_has_text(tmp_path: Path):
    """Multi-cell <tr> container_name ('INV-102 Aperture Cloud $3,450 Pending Approve') must compile has_text to 'INV-102'."""
    snap_before = (
        '- main:\n'
        '  - table:\n'
        '    - row:\n'
        '      - cell:\n'
        '        - checkbox "Select row" [ref=e47]\n'
        '      - cell "INV-102"\n'
        '      - cell "Aperture Cloud"\n'
        '      - cell "$3,450"\n'
        '      - cell "Pending"\n'
        '      - cell:\n'
        '        - button "Approve"'
    )
    snap_after = (
        '- main:\n'
        '  - table:\n'
        '    - row:\n'
        '      - cell:\n'
        '        - checkbox "Select row" [checked] [ref=e47]\n'
        '      - cell "INV-102"\n'
        '      - cell "Aperture Cloud"\n'
        '      - cell "$3,450"\n'
        '      - cell "Pending"\n'
        '      - cell:\n'
        '        - button "Approve"'
    )

    # Case 1: target carries concise container_anchor_text="INV-102" while ControlSnapshot has full innerText container_name
    trace_with_anchor = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_after],
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "click",
                "target": {
                    "role": "checkbox",
                    "name": "Select row",
                    "observed_index": 0,
                    "container_role": "row",
                    "container_anchor_text": "INV-102",
                    "container": {"role": "row", "anchor": "INV-102"},
                },
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "before_control_states": [
                    {
                        "key": "Select row",
                        "role": "checkbox",
                        "accessible_name": "Select row",
                        "checked": False,
                        "visible": True,
                        "container_role": "row",
                        "container_name": "INV-102 Aperture Cloud $3,450 Pending Approve",
                    }
                ],
                "after_control_states": [
                    {
                        "key": "Select row",
                        "role": "checkbox",
                        "accessible_name": "Select row",
                        "checked": True,
                        "visible": True,
                        "container_role": "row",
                        "container_name": "INV-102 Aperture Cloud $3,450 Pending Approve",
                    }
                ],
            }
        ],
    }

    plan_1 = compile_trace_to_test_plan_ir(
        module_name="row_anchor_target",
        class_name="RowAnchorTargetPage",
        test_title="Select row checkbox uses concise cell anchor",
        compact_trace=trace_with_anchor,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Select row INV-102"}],
        base_url="https://app.example.test/invoices",
    )
    row_locs_1 = [loc for loc in plan_1.locators if loc.container and loc.container.role == "row"]
    assert row_locs_1 and all(loc.container.has_text == "INV-102" for loc in row_locs_1), row_locs_1

    pom_1 = tmp_path / "pages" / "RowAnchorTargetPage.ts"
    spec_1 = tmp_path / "tests" / "row_anchor_target.spec.ts"
    emit_test_plan_to_files(plan_1, str(pom_1), str(spec_1))
    pom_1_txt = pom_1.read_text(encoding="utf-8")
    assert 'filter({ hasText: "INV-102" })' in pom_1_txt
    assert "INV-102 Aperture Cloud $3,450 Pending Approve" not in pom_1_txt
    _validate_ast(pom_1, spec_1)

    # Case 2: target omits container_anchor_text; _cs_container extracts single-cell anchor from multi-cell row
    trace_no_anchor = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_after],
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "click",
                "target": {"role": "checkbox", "name": "Select row", "observed_index": 0},
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "before_control_states": [
                    {
                        "key": "Select row",
                        "role": "checkbox",
                        "accessible_name": "Select row",
                        "checked": False,
                        "visible": True,
                        "container_role": "row",
                        "container_name": "INV-102 Aperture Cloud $3,450 Pending Approve",
                    }
                ],
                "after_control_states": [
                    {
                        "key": "Select row",
                        "role": "checkbox",
                        "accessible_name": "Select row",
                        "checked": True,
                        "visible": True,
                        "container_role": "row",
                        "container_name": "INV-102 Aperture Cloud $3,450 Pending Approve",
                    }
                ],
            }
        ],
    }

    plan_2 = compile_trace_to_test_plan_ir(
        module_name="row_anchor_fallback",
        class_name="RowAnchorFallbackPage",
        test_title="Select row checkbox extracts single-cell anchor without target anchor",
        compact_trace=trace_no_anchor,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Select row INV-102"}],
        base_url="https://app.example.test/invoices",
    )
    row_locs_2 = [loc for loc in plan_2.locators if loc.container and loc.container.role == "row"]
    assert row_locs_2 and all(loc.container.has_text == "INV-102" for loc in row_locs_2), row_locs_2

    pom_2 = tmp_path / "pages" / "RowAnchorFallbackPage.ts"
    spec_2 = tmp_path / "tests" / "row_anchor_fallback.spec.ts"
    emit_test_plan_to_files(plan_2, str(pom_2), str(spec_2))
    pom_2_txt = pom_2.read_text(encoding="utf-8")
    assert 'filter({ hasText: "INV-102" })' in pom_2_txt
    assert "INV-102 Aperture Cloud $3,450 Pending Approve" not in pom_2_txt
    _validate_ast(pom_2, spec_2)


def test_m2_unnamed_main_landmark_does_not_emit_fake_heading_container_name(tmp_path: Path):
    """When ARIA snapshot has unnamed `- main [ref=e2]:` + heading 'Invoice Queue', never emit getByRole('main', { name: 'Invoice Queue' })."""
    snap_before = (
        '- main [ref=e2]:\n'
        '  - heading "Invoice Queue" [level=1] [ref=e3]\n'
        '  - combobox "Status filter" [ref=e6]:\n'
        '    - option "All" [selected]\n'
        '    - option "Pending"\n'
        '    - option "Approved"'
    )
    snap_after = (
        '- main [ref=e2]:\n'
        '  - heading "Invoice Queue" [level=1] [ref=e3]\n'
        '  - combobox "Status filter" [ref=e6]:\n'
        '    - option "All"\n'
        '    - option "Pending"\n'
        '    - option "Approved" [selected]'
    )
    trace = {
        "status": "observed",
        "initial_snapshot": snap_before,
        "snapshots": [snap_after],
        "actions": [
            {
                "sequence": 0,
                "step_index": 0,
                "action": "select",
                "option_value": "Approved",
                "target": {
                    "role": "combobox",
                    "name": "Status filter",
                    "observed_index": 0,
                    "container_role": "main",
                    "container_name": "Invoice Queue",
                },
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "before_control_states": [
                    {
                        "key": "Status filter",
                        "tag": "select",
                        "role": "combobox",
                        "accessible_name": "Status filter",
                        "dom_value": "all",
                        "selected_label": "All",
                        "container_role": "main",
                        "container_name": "Invoice Queue",
                        "visible": True,
                    }
                ],
                "after_control_states": [
                    {
                        "key": "Status filter",
                        "tag": "select",
                        "role": "combobox",
                        "accessible_name": "Status filter",
                        "dom_value": "approved",
                        "selected_label": "Approved",
                        "container_role": "main",
                        "container_name": "Invoice Queue",
                        "visible": True,
                    }
                ],
            }
        ],
    }

    plan = compile_trace_to_test_plan_ir(
        module_name="unnamed_main",
        class_name="UnnamedMainPage",
        test_title="Unnamed main landmark reuses combobox without fake heading name",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Filter Status filter to Approved"}],
        base_url="https://app.example.test/invoices",
    )
    pom_path = tmp_path / "pages" / "UnnamedMainPage.ts"
    spec_path = tmp_path / "tests" / "unnamed_main.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_txt = pom_path.read_text(encoding="utf-8")
    spec_txt = spec_path.read_text(encoding="utf-8")

    assert 'getByRole("main", { name: "Invoice Queue"' not in pom_txt
    assert 'statusFilterCombobox).toHaveValue("approved")' in spec_txt
    _validate_ast(pom_path, spec_path)
