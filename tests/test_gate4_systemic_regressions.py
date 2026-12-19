"""Offline regression tests for Gate 4 universal systemic fixes (zero site-specific logic)."""
from __future__ import annotations

from schemas.test_plan_ir import ActionKind, ActionRole, AssertionKind
from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files


def test_systemic_no_to_be_visible_bound_to_native_option_role():
    """Native <option> elements inside a closed <select> are always hidden in Chromium and must never be bound to toBeVisible()."""
    compact_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 1,
                "action": "select",
                "option_value": "approved",
                "target": {"role": "combobox", "name": "Status filter", "observed_index": 0},
                "before_url": "https://app.example.test/queue",
                "after_url": "https://app.example.test/queue",
                "semantic_delta": {
                    "removed": [],
                    "added": [
                        {"role": "option", "name": "Approved"},
                        {"role": "cell", "name": "Approved"},
                    ],
                },
                "rendered_text_delta": {"removed": [], "added": ["Approved"]},
                "before_control_states": [
                    {"key": "status", "role": "combobox", "accessible_name": "Status filter", "dom_value": "all", "selected_label": "All"}
                ],
                "after_control_states": [
                    {"key": "status", "role": "combobox", "accessible_name": "Status filter", "dom_value": "approved", "selected_label": "Approved"}
                ],
            }
        ],
        "final_observed_text_lines": ["Approved", "Record-42"],
        "final_role_names": [["combobox", "Status filter"], ["option", "Approved"], ["cell", "Approved"]],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="queue",
        class_name="QueuePage",
        test_title="Filter status",
        compact_trace=compact_trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Change Status filter to Approved and verify Approved is shown."}],
        base_url="https://app.example.test/queue",
    )
    loc_by_prop = {loc.property_name: loc for loc in plan.locators}
    for call in plan.spec_flow:
        if call.step_type == "assertion" and call.assertion and call.assertion.kind == AssertionKind.TO_BE_VISIBLE:
            loc = loc_by_prop.get(call.assertion.target_property or "")
            assert loc is None or (loc.role or "").lower() != "option", (
                f"Forbidden toBeVisible() bound to native <option>: {loc}"
            )


def test_systemic_no_end_of_test_to_have_value_on_unmounted_wizard_textbox():
    """Multi-step wizards hide Step-1 inputs before the final summary; compiler must not emit end-of-test toHaveValue on unmounted inputs."""
    compact_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 1,
                "action": "type",
                "value": "Northstar Org",
                "target": {"role": "textbox", "name": "Organization Name", "observed_index": 0},
                "before_url": "https://app.example.test/setup",
                "after_url": "https://app.example.test/setup",
                "before_snapshot": '- textbox "Organization Name" [ref=e1]\n- button "Next" [ref=e2]',
                "after_snapshot": '- textbox "Organization Name" [ref=e1]\n- button "Next" [ref=e2]',
            },
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "button", "name": "Finish", "observed_index": 0},
                "before_url": "https://app.example.test/setup",
                "after_url": "https://app.example.test/setup",
                "before_snapshot": '- button "Finish" [ref=e3]',
                "after_snapshot": '- heading "Setup Complete" [ref=e4]\n- status "Ready: Northstar Org" [ref=e5]',
                "semantic_delta": {
                    "removed": [{"role": "button", "name": "Finish"}],
                    "added": [
                        {"role": "heading", "name": "Setup Complete"},
                        {"role": "status", "name": "Ready: Northstar Org"},
                    ],
                },
                "rendered_text_delta": {"removed": [], "added": ["Setup Complete", "Ready: Northstar Org"]},
            },
        ],
        "final_observed_text_lines": ["Setup Complete", "Ready: Northstar Org"],
        "final_role_names": [["heading", "Setup Complete"], ["status", "Ready: Northstar Org"]],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="setup",
        class_name="SetupPage",
        test_title="Complete setup wizard",
        compact_trace=compact_trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Enter Organization Name 'Northstar Org', click Finish, and verify 'Setup Complete' and 'Northstar Org' are displayed."}],
        base_url="https://app.example.test/setup",
    )
    loc_by_prop = {loc.property_name: loc for loc in plan.locators}
    for call in plan.spec_flow:
        if call.step_type == "assertion" and call.assertion and call.assertion.kind == AssertionKind.TO_HAVE_VALUE:
            loc = loc_by_prop.get(call.assertion.target_property or "")
            assert loc is None or loc.value != "Organization Name", (
                "Must not emit end-of-test toHaveValue on textbox unmounted in final wizard step"
            )


def test_systemic_completed_milestones_finalize_cleanly_on_repeated_action_guard():
    """When all milestones are already satisfied, a repeated-action guard must finalize as completed instead of gap."""
    import asyncio
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    class _FakeMCP:
        def __init__(self):
            self.step = 0

        async def call_tool(self, name: str, args: dict):
            if name == "browser_navigate":
                return "ok"
            if name == "browser_click":
                self.step += 1
                return "ok"
            if name == "browser_snapshot":
                if self.step == 0:
                    return 'Page URL: https://app.example.test/\n- button "Submit" [ref=e1]'
                return 'Page URL: https://app.example.test/\n- button "Submit" [ref=e1]\n- status "Saved" [ref=e2]'
            if name == "browser_evaluate":
                import json as _json
                return _json.dumps({"url": "https://app.example.test/", "text": "Saved" if self.step else "Initial"})
            return ""

    turns = {"n": 0}

    async def fake_decision(_prompt: str, _schema: dict):
        turns["n"] += 1
        # Both turns try to click Submit (id 0); turn 1 satisfies milestone, turn 2 hits repeated-action guard
        return {
            "evaluation_previous_goal": "unknown",
            "memory": "Click Submit",
            "goal_achieved": False,
            "is_request_satisfied": False,
            "is_progress_being_made": True,
            "is_in_loop": False,
            "action": "click",
            "target_id": 0,
            "reason": "Click Submit",
        }

    runner = FlowExplorerV2Runner(_FakeMCP(), "https://app.example.test/", decision_fn=fake_decision)
    res = asyncio.run(runner.run("https://app.example.test/", "Click Submit"))
    assert res["status"] == "observed", f"Expected observed, got {res['status']} (gap={res.get('gap')})"


def test_systemic_to_be_checked_rescopes_mutated_row_container_text():
    """When a later action mutates a row's status text (Pending -> Approved), end-of-test toBeChecked() must not reuse stale pre-mutation row text."""
    compact_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {
                    "role": "checkbox",
                    "name": "Select row",
                    "observed_index": 0,
                    "container_role": "row",
                    "container_name": "REC-102 Alpha Pending Approve",
                    "container_anchor_text": "REC-102 Alpha Pending Approve",
                },
                "before_url": "https://app.example.test/table",
                "after_url": "https://app.example.test/table",
                "before_snapshot": '- row "REC-102 Alpha Pending Approve"\n  - checkbox "Select row" [ref=e1]',
                "after_snapshot": '- row "REC-102 Alpha Pending Approve"\n  - checkbox "Select row" [checked] [ref=e1]',
                "before_control_states": [
                    {"key": "cb1", "role": "checkbox", "accessible_name": "Select row", "checked": False, "container_role": "row", "container_name": "REC-102 Alpha Pending Approve"}
                ],
                "after_control_states": [
                    {"key": "cb1", "role": "checkbox", "accessible_name": "Select row", "checked": True, "container_role": "row", "container_name": "REC-102 Alpha Pending Approve"}
                ],
            },
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "button", "name": "Approve", "observed_index": 0},
                "before_url": "https://app.example.test/table",
                "after_url": "https://app.example.test/table",
                "before_snapshot": '- row "REC-102 Alpha Pending Approve"\n  - button "Approve" [ref=e2]',
                "after_snapshot": '- row "REC-102 Alpha Approved Approve"\n  - checkbox "Select row" [checked] [ref=e1]',
                "semantic_delta": {
                    "removed": [{"role": "cell", "name": "Pending"}],
                    "added": [{"role": "cell", "name": "Approved"}],
                },
                "rendered_text_delta": {"removed": ["Pending"], "added": ["Approved"]},
            },
        ],
        "final_observed_text_lines": ["REC-102", "Alpha", "Approved"],
        "final_role_names": [["row", "REC-102 Alpha Approved Approve"], ["cell", "Approved"], ["checkbox", "Select row"]],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="records",
        class_name="RecordsPage",
        test_title="Select and approve row",
        compact_trace=compact_trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Check Select row for REC-102 and click Approve to verify Approved."}],
        base_url="https://app.example.test/table",
    )
    loc_by_prop = {loc.property_name: loc for loc in plan.locators}
    for call in plan.spec_flow:
        if call.step_type == "assertion" and call.assertion and call.assertion.kind == AssertionKind.TO_BE_CHECKED:
            loc = loc_by_prop.get(call.assertion.target_property or "")
            if loc and loc.container and loc.container.has_text:
                assert "Pending" not in loc.container.has_text, f"Stale pre-mutation row text kept on toBeChecked: {loc.container.has_text}"
                assert "Approved" in loc.container.has_text


def test_systemic_button_toggle_milestone_satisfies_without_breaking_checkbox_direction():
    """A state-changing button click matching a 'Mark ...' toggle milestone must satisfy it so downstream milestones (e.g. Delete) can proceed."""
    from agents.explorer_v2.ledger import MilestoneTracker, StateFingerprint, decompose_workflow_milestones

    tracker = MilestoneTracker(decompose_workflow_milestones("Click Mark Verified and then click Delete."))
    assert [m.kind for m in tracker.milestones] == ["toggle", "delete"]

    fp0 = StateFingerprint(url="https://app.example.test/", ax_structure_hash="a0", control_states_hash="c0", modal_state_hash="", container_state_hash="k0", digest="d0")
    fp1 = StateFingerprint(url="https://app.example.test/", ax_structure_hash="a1", control_states_hash="c1", modal_state_hash="", container_state_hash="k0", digest="d1")
    fp2 = StateFingerprint(url="https://app.example.test/", ax_structure_hash="a2", control_states_hash="c2", modal_state_hash="", container_state_hash="k0", digest="d2")

    sat1 = tracker.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Mark Verified"},
        before_url="https://app.example.test/",
        after_url="https://app.example.test/",
        before_snapshot='- button "Mark Verified" [ref=e1]',
        after_snapshot='- status "Item verified" [ref=e2]\n- button "Delete" [ref=e3]',
        before_controls=[],
        after_controls=[],
        before_fp=fp0,
        after_fp=fp1,
    )
    assert sat1 == ["M1"]

    sat2 = tracker.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Delete"},
        before_url="https://app.example.test/",
        after_url="https://app.example.test/",
        before_snapshot='- button "Delete" [ref=e3]',
        after_snapshot='- status "Item deleted" [ref=e4]',
        before_controls=[],
        after_controls=[],
        before_fp=fp1,
        after_fp=fp2,
    )
    assert sat2 == ["M2"]
    assert tracker.pending_milestones() == []


def test_systemic_strict_chronological_order_post_login_expense_flow(tmp_path):
    """Post-login fills must stay strictly after Sign In click, and LOGIN_SETUP must stop at Sign In."""
    compact_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "${ENV:TEST_USERNAME}",
                "target": {"role": "textbox", "name": "Username", "observed_index": 0},
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
            {
                "sequence": 1,
                "action": "type",
                "value": "${ENV:TEST_PASSWORD}",
                "target": {"role": "textbox", "name": "Password", "observed_index": 0},
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "button", "name": "Sign In", "observed_index": 0},
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
            {
                "sequence": 3,
                "action": "type",
                "value": "Team Flight",
                "target": {"role": "textbox", "name": "Description", "observed_index": 0},
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
            {
                "sequence": 4,
                "action": "type",
                "value": "420",
                "target": {"role": "textbox", "name": "Amount", "observed_index": 0},
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
            {
                "sequence": 5,
                "action": "click",
                "target": {"role": "button", "name": "Add Expense", "observed_index": 0},
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
            {
                "sequence": 6,
                "action": "click",
                "target": {"role": "button", "name": "Mark Reimbursed", "observed_index": 0},
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
            {
                "sequence": 7,
                "action": "reload",
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
            {
                "sequence": 8,
                "action": "click",
                "target": {"role": "button", "name": "Delete", "observed_index": 0},
                "before_url": "https://app.example.test/ledger",
                "after_url": "https://app.example.test/ledger",
            },
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="home",
        class_name="HomePage",
        test_title="Sign in and manage expenses",
        compact_trace=compact_trace,
        base_url="https://app.example.test/ledger",
    )
    steps = plan.methods[0].steps
    assert [(s.target_property, s.kind) for s in steps] == [
        ("usernameTextbox", ActionKind.FILL),
        ("passwordTextbox", ActionKind.FILL),
        ("signInButton", ActionKind.CLICK),
        ("descriptionTextbox", ActionKind.FILL),
        ("amountTextbox", ActionKind.FILL),
        ("addExpenseButton", ActionKind.CLICK),
        ("markReimbursedButton", ActionKind.CLICK),
        ("deleteButton", ActionKind.CLICK),
    ]
    assert [s.action_role for s in steps[:3]] == [
        ActionRole.LOGIN_SETUP,
        ActionRole.LOGIN_SETUP,
        ActionRole.LOGIN_SETUP,
    ]
    assert steps[3].target_property == "descriptionTextbox"
    assert steps[3].action_role == ActionRole.BUSINESS_MUTATION
    assert all(s.action_role != ActionRole.LOGIN_SETUP for s in steps[3:])

    pom_path = tmp_path / "pages" / "HomePage.ts"
    spec_path = tmp_path / "tests" / "home.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    signin_pos = pom_text.find("this.signInButton.click()")
    desc_fill_pos = pom_text.find('this.descriptionTextbox.fill("Team Flight")')
    assert signin_pos != -1
    assert desc_fill_pos != -1
    assert signin_pos < desc_fill_pos, "signInButton.click() must precede descriptionTextbox.fill()"


def test_systemic_strict_chronological_order_generic_submit_confirm_save_apply_before_fill(tmp_path):
    """Click actions (Confirm/Save/Apply/Submit) must never be deferred behind subsequent fills, selects, or checks."""
    compact_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {"role": "button", "name": "Confirm", "observed_index": 0},
                "before_url": "https://app.example.test/workflow",
                "after_url": "https://app.example.test/workflow",
            },
            {
                "sequence": 1,
                "action": "fill",
                "value": "Audit note",
                "target": {"role": "textbox", "name": "Notes", "observed_index": 0},
                "before_url": "https://app.example.test/workflow",
                "after_url": "https://app.example.test/workflow",
            },
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "button", "name": "Save", "observed_index": 0},
                "before_url": "https://app.example.test/workflow",
                "after_url": "https://app.example.test/workflow",
            },
            {
                "sequence": 3,
                "action": "select",
                "option_value": "closed",
                "target": {"role": "combobox", "name": "Status", "observed_index": 0},
                "before_url": "https://app.example.test/workflow",
                "after_url": "https://app.example.test/workflow",
            },
            {
                "sequence": 4,
                "action": "click",
                "target": {"role": "button", "name": "Apply", "observed_index": 0},
                "before_url": "https://app.example.test/workflow",
                "after_url": "https://app.example.test/workflow",
            },
            {
                "sequence": 5,
                "action": "check",
                "target": {"role": "checkbox", "name": "Acknowledge", "observed_index": 0},
                "before_url": "https://app.example.test/workflow",
                "after_url": "https://app.example.test/workflow",
            },
            {
                "sequence": 6,
                "action": "click",
                "target": {"role": "button", "name": "Submit", "observed_index": 0},
                "before_url": "https://app.example.test/workflow",
                "after_url": "https://app.example.test/workflow",
            },
            {
                "sequence": 7,
                "action": "fill",
                "value": "Done",
                "target": {"role": "textbox", "name": "Follow-up", "observed_index": 0},
                "before_url": "https://app.example.test/workflow",
                "after_url": "https://app.example.test/workflow",
            },
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="workflow",
        class_name="WorkflowPage",
        test_title="Generic multi-step workflow preserves click order",
        compact_trace=compact_trace,
        base_url="https://app.example.test/workflow",
    )
    steps = plan.methods[0].steps
    assert [(s.target_property, s.kind) for s in steps] == [
        ("confirmButton", ActionKind.CLICK),
        ("notesTextbox", ActionKind.FILL),
        ("saveButton", ActionKind.CLICK),
        ("statusCombobox", ActionKind.SELECT_OPTION),
        ("applyButton", ActionKind.CLICK),
        ("acknowledgeCheckbox", ActionKind.CHECK),
        ("submitButton", ActionKind.CLICK),
        ("followUpTextbox", ActionKind.FILL),
    ]

    pom_path = tmp_path / "pages" / "WorkflowPage.ts"
    spec_path = tmp_path / "tests" / "workflow.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    expected_calls = [
        "this.confirmButton.click()",
        'this.notesTextbox.fill("Audit note")',
        "this.saveButton.click()",
        'this.statusCombobox.selectOption("closed")',
        "this.applyButton.click()",
        "this.acknowledgeCheckbox.check()",
        "this.submitButton.click()",
        'this.followUpTextbox.fill("Done")',
    ]
    positions = [pom_text.find(call) for call in expected_calls]
    assert all(p != -1 for p in positions), f"Missing emitted call in {pom_text}"
    assert positions == sorted(positions), f"Emitted calls out of chronological order: {positions}"


def test_systemic_unsorted_sequence_normalized_and_dialog_hoist_preserved(tmp_path):
    """Out-of-order integer sequence values must be normalized monotonically while preserving HANDLE_DIALOG hoisting."""
    compact_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 2,
                "action": "click",
                "target": {"role": "button", "name": "Delete Account", "observed_index": 0},
                "before_url": "https://app.example.test/account",
                "after_url": "https://app.example.test/account",
            },
            {
                "sequence": 0,
                "action": "fill",
                "value": "alice",
                "target": {"role": "textbox", "name": "Username", "observed_index": 0},
                "before_url": "https://app.example.test/account",
                "after_url": "https://app.example.test/account",
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Sign In", "observed_index": 0},
                "before_url": "https://app.example.test/account",
                "after_url": "https://app.example.test/account",
            },
            {
                "sequence": 3,
                "action": "handle_dialog",
                "dialog_action": "accept",
                "target": {"role": "button", "name": "Delete Account", "observed_index": 0},
                "before_url": "https://app.example.test/account",
                "after_url": "https://app.example.test/account",
            },
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="account",
        class_name="AccountPage",
        test_title="Unsorted sequence normalized with dialog hoist",
        compact_trace=compact_trace,
        base_url="https://app.example.test/account",
    )
    steps = plan.methods[0].steps
    assert [(s.target_property, s.kind) for s in steps] == [
        ("usernameTextbox", ActionKind.FILL),
        ("signInButton", ActionKind.CLICK),
        ("", ActionKind.HANDLE_DIALOG),
        ("deleteAccountButton", ActionKind.CLICK),
    ]

    pom_path = tmp_path / "pages" / "AccountPage.ts"
    spec_path = tmp_path / "tests" / "account.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    signin_pos = pom_text.find("this.signInButton.click()")
    dialog_pos = pom_text.find("this.page.once('dialog'")
    if dialog_pos == -1:
        dialog_pos = pom_text.find('this.page.once("dialog"')
    delete_pos = pom_text.find("this.deleteAccountButton.click()")
    assert signin_pos != -1 and dialog_pos != -1 and delete_pos != -1
    assert signin_pos < dialog_pos < delete_pos

