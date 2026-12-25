"""Site-agnostic unit tests for the 4 general core pipeline lockdown fixes."""
from __future__ import annotations

from agents.explorer_v2.ledger import GoalChecklistItem, ground_checklist_evidence
from schemas.test_plan_ir import AssertionKind
from utils.assertion_policy import required_value_dimensions
from utils.ir_compiler import compile_trace_to_test_plan_ir


# ---------------------------------------------------------------------------
# 1. Split Action-Evidence vs. Screen-Evidence Grounding
# ---------------------------------------------------------------------------


def test_split_action_vs_screen_grounding_allows_recorded_input_and_blocks_hallucinated_screen():
    final_snap = '- main:\n  - heading "Welcome Home" [level=1] [active] [ref=e10]\n  - generic [expanded] [ref=e11]: Account Active\n'
    rendered_refs = {"e10", "e11"}
    executed = [
        {
            "action": {"action": "type", "text": "demo_user"},
            "target": {"role": "textbox", "name": "Account ID"},
            "before_url": "https://app.example.test/entry",
            "after_url": "https://app.example.test/entry",
            "after_input_values": {"Account ID": "demo_user", "Secret Key": "[MASKED]"},
        },
        {
            "action": {"action": "click"},
            "target": {"role": "button", "name": "Continue"},
            "before_url": "https://app.example.test/entry",
            "after_url": "https://app.example.test/home",
        },
    ]

    # Valid action_steps (for masked/disappearing inputs) + valid evidence_refs (regardless of ARIA flags) pass
    missing_ok = ground_checklist_evidence(
        [
            GoalChecklistItem(requirement="Enter Secret Key", status="done", action_steps=[1], note="Filled masked input"),
            GoalChecklistItem(requirement="Click Continue", status="done", action_steps=[2]),
            GoalChecklistItem(requirement="Verify Welcome Home is visible", status="done", evidence_refs=["e10", "e11"]),
        ],
        snapshot=final_snap,
        rendered_text="Welcome Home\nAccount Active",
        current_url="https://app.example.test/home",
        executed_actions=executed,
        rendered_refs=rendered_refs,
    )
    assert missing_ok == []

    # Fabricated evidence_refs MUST still fail closed (hallucination protection)
    missing_bad_ref = ground_checklist_evidence(
        [
            GoalChecklistItem(requirement="Verify confirmation banner is visible", status="done", evidence_refs=["e404"]),
        ],
        snapshot=final_snap,
        rendered_text="Welcome Home\nAccount Active",
        current_url="https://app.example.test/home",
        executed_actions=executed,
        rendered_refs=rendered_refs,
    )
    assert len(missing_bad_ref) == 1
    assert "e404" in missing_bad_ref[0]

    # Failed or non-existent action_steps MUST still fail closed
    executed_with_fail = executed + [{"action": {"action": "click"}, "failed": True}]
    missing_bad_step = ground_checklist_evidence(
        [
            GoalChecklistItem(requirement="Click failed step", status="done", action_steps=[3]),
        ],
        snapshot=final_snap,
        rendered_text="Welcome Home\nAccount Active",
        current_url="https://app.example.test/home",
        executed_actions=executed_with_fail,
        rendered_refs=rendered_refs,
    )
    assert len(missing_bad_step) == 1
    assert "3" in missing_bad_step[0]


def test_tag_agnostic_bracket_normalization_and_aria_formatted_action_quotes():
    raw_snap = (
        '- main:\n'
        '  - heading "Overview" [level=3] [focused] [ref=e5]\n'
        '  - textbox "Group" [active] [ref=e6]: Core\n'
        '  - link "Section A" [expanded] [ref=e7]:\n'
    )
    rendered_refs = {"e5", "e6", "e7"}
    executed = [
        {
            "action": {"action": "click"},
            "target": {"role": "link", "name": "Section A"},
        },
        {
            "action": {"action": "type", "text": "Core"},
            "target": {"role": "textbox", "name": "Group"},
            "after_input_values": {"Group": "Core"},
        },
    ]

    # Both structured IDs and permissive legacy quotes (when actions succeeded) pass cleanly
    missing = ground_checklist_evidence(
        [
            GoalChecklistItem(requirement="Click Section A link", status="done", action_steps=[1]),
            GoalChecklistItem(requirement="Fill Group field", status="done", action_steps=[2], evidence_refs=["e6"]),
            GoalChecklistItem(requirement="Verify Overview heading is visible", status="done", evidence_refs=["e5"]),
            GoalChecklistItem(requirement="Legacy note fallback", status="done", evidence_quotes=['link "Section A" [ref=e7]: [in: region]']),
        ],
        snapshot=raw_snap,
        rendered_text="Overview",
        current_url="https://app.example.test/section-a",
        executed_actions=executed,
        rendered_refs=rendered_refs,
    )
    assert missing == []


# ---------------------------------------------------------------------------
# 2. Compiler-Verdict Shared Value-Verification Alignment
# ---------------------------------------------------------------------------


def test_compiler_emits_resilient_value_assertion_when_outcome_requests_amount():
    assert "price_or_amount" in required_value_dimensions("Verify the item cost and availability are visible")

    snap0 = '- main:\n  - link "Item One" [ref=e1]\n'
    snap1 = (
        '- main:\n'
        '  - heading "Item One" [level=1]\n'
        '  - paragraph: "$24.95"\n'
        '  - paragraph: "Available now"\n'
    )
    trace = {
        "status": "observed",
        "initial_snapshot": snap0,
        "final_snapshot": snap1,
        "final_url": "https://catalog.example.test/items/1",
        "snapshots": {
            "initial https://catalog.example.test/": snap0,
            "step_0 https://catalog.example.test/items/1": snap1,
        },
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click", "reason": "Open Item One"},
                "target": {"role": "link", "name": "Item One", "ref": "e1"},
                "before_url": "https://catalog.example.test/",
                "after_url": "https://catalog.example.test/items/1",
                "before_snapshot": snap0,
                "after_snapshot": snap1,
            }
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="catalog",
        class_name="CatalogPage",
        test_title="Open Item One and verify the item heading and price are visible.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify heading and price are visible", "assertion_required": True}],
        base_url="https://catalog.example.test/",
    )
    val_asserts = [
        s.assertion
        for s in plan.spec_flow
        if s.step_type == "assertion" and s.assertion and s.assertion.kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT)
    ]
    assert any(a.obligation_id == "O1" and (a.expected_regex_pattern or a.expected_value) for a in val_asserts), (
        f"Expected O1 value-verifying assertion, got: {[(s.assertion.obligation_id, s.assertion.kind) for s in plan.spec_flow if s.assertion]}"
    )


# ---------------------------------------------------------------------------
# 3. Suppress Noisy Cross-URL .not.toBeVisible() Assertions
# ---------------------------------------------------------------------------


def test_cross_url_navigation_suppresses_noisy_not_to_be_visible_for_previous_page_items():
    snap0 = (
        '- main:\n'
        '  - list:\n'
        '    - listitem: "Step A instructions"\n'
        '    - listitem: "Step B instructions"\n'
        '  - button "Proceed" [ref=e1]\n'
    )
    snap1 = '- main:\n  - heading "Destination Ready" [level=1]\n'
    trace = {
        "status": "observed",
        "initial_snapshot": snap0,
        "final_snapshot": snap1,
        "final_url": "https://app.example.test/done",
        "snapshots": {
            "initial https://app.example.test/start": snap0,
            "step_0 https://app.example.test/done": snap1,
        },
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click", "reason": "Proceed"},
                "target": {"role": "button", "name": "Proceed", "ref": "e1"},
                "before_url": "https://app.example.test/start",
                "after_url": "https://app.example.test/done",
                "before_snapshot": snap0,
                "after_snapshot": snap1,
            }
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="start",
        class_name="StartPage",
        test_title="Click Proceed and verify Destination Ready is visible.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Destination Ready is visible", "assertion_required": True}],
        base_url="https://app.example.test/start",
    )
    neg_asserts = [
        s.assertion
        for s in plan.spec_flow
        if s.step_type == "assertion" and s.assertion and s.assertion.kind == AssertionKind.NOT_TO_BE_VISIBLE
    ]
    assert neg_asserts == [], f"Unexpected cross-URL not.toBeVisible assertions: {[a.description for a in neg_asserts]}"


# ---------------------------------------------------------------------------
# 4. Suppress Persistence Readback toHaveValue() on Unmounted/Closed Modal Inputs
# ---------------------------------------------------------------------------


def test_closed_modal_inputs_never_emit_persistence_readback_to_have_value():
    snap0 = '- main:\n  - textbox "Filter records" [ref=e1]\n  - button "New Entry" [ref=e2]\n'
    snap1 = (
        '- main:\n  - textbox "Filter records" [ref=e1]\n'
        '- dialog "Entry Form":\n  - textbox "Title Field" [ref=e3]\n  - textbox "Team Field" [ref=e4]\n  - button "Save" [ref=e5]\n'
    )
    snap2 = (
        '- main:\n  - textbox "Filter records" [ref=e1]\n'
        '  - table:\n    - row:\n      - cell "Alpha"\n      - cell "Platform"\n'
    )
    trace = {
        "status": "observed",
        "initial_snapshot": snap0,
        "final_snapshot": snap2,
        "final_url": "https://app.example.test/records",
        "snapshots": {
            "initial https://app.example.test/records": snap0,
            "step_0 https://app.example.test/records": snap1,
            "step_3 https://app.example.test/records": snap2,
        },
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "New Entry", "ref": "e2"},
                "before_url": "https://app.example.test/records",
                "after_url": "https://app.example.test/records",
                "before_snapshot": snap0,
                "after_snapshot": snap1,
            },
            {
                "sequence": 1,
                "action": {"action": "type", "text": "Alpha"},
                "target": {"role": "textbox", "name": "Title Field", "ref": "e3"},
                "before_url": "https://app.example.test/records",
                "after_url": "https://app.example.test/records",
                "before_snapshot": snap1,
                "after_snapshot": snap1,
            },
            {
                "sequence": 2,
                "action": {"action": "type", "text": "Platform"},
                "target": {"role": "textbox", "name": "Team Field", "ref": "e4"},
                "before_url": "https://app.example.test/records",
                "after_url": "https://app.example.test/records",
                "before_snapshot": snap1,
                "after_snapshot": snap1,
            },
            {
                "sequence": 3,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Save", "ref": "e5"},
                "before_url": "https://app.example.test/records",
                "after_url": "https://app.example.test/records",
                "before_snapshot": snap1,
                "after_snapshot": snap2,
                # Only the page's unrelated searchbox remains mounted after modal closes
                "after_control_states": [
                    {"role": "textbox", "accessible_name": "Filter records", "dom_value": "", "visible": True}
                ],
            },
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="records",
        class_name="RecordsPage",
        test_title="Click 'New Entry', fill Title Field 'Alpha' and Team Field 'Platform', click 'Save', and verify 'Alpha' appears in the table.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify 'Alpha' appears in the table", "assertion_required": True}],
        base_url="https://app.example.test/records",
    )
    to_have_val_asserts = [
        s.assertion
        for s in plan.spec_flow
        if s.step_type == "assertion" and s.assertion and s.assertion.kind == AssertionKind.TO_HAVE_VALUE
    ]
    assert to_have_val_asserts == [], f"Unexpected toHaveValue on closed modal inputs: {[a.description for a in to_have_val_asserts]}"


# ── Fix 1: Regex pattern emission & empty-text assertion rejection ──────────
def test_ts_emitter_emits_regex_pattern_and_ast_rejects_empty_text(tmp_path):
    """ts_emitter must emit regex literals for to_contain_text with expected_regex_pattern,
    refuse empty text assertions, and ast_validator must reject toContainText("")."""
    import subprocess
    from pathlib import Path
    from schemas.test_plan_ir import (
        AssertionIR,
        AssertionKind,
        LocatorChainIR,
        ProvenanceTag,
        SpecCallIR,
        TestPlanIR,
    )

    repo_root = Path(__file__).resolve().parent.parent
    emitter_js = repo_root / "validators" / "ts_emitter.js"
    ast_js = repo_root / "validators" / "ast_validator.js"

    ir = TestPlanIR(
        module_name="catalog_item",
        pom_class_name="CatalogItemPage",
        pom_instance_name="catalogItemPage",
        test_title="Verify price regex on item page",
        base_url_fallback="https://app.example.test/item",
        locators=[
            LocatorChainIR(
                property_name="priceLabel",
                strategy="getByTestId",
                value="item-price",
            )
        ],
        methods=[],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="/item"),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify price format",
                    target_property="priceLabel",
                    kind=AssertionKind.TO_CONTAIN_TEXT,
                    expected_value=None,
                    expected_regex_pattern=r"\$\d+\.\d{2}",
                    expected_regex_flags="i",
                ),
            ),
        ],
    )
    ir_path = tmp_path / "catalog.ir.json"
    ir_path.write_text(ir.model_dump_json(indent=2), encoding="utf-8")
    pom_out = tmp_path / "out" / "pages" / "catalog_itemPage.ts"
    spec_out = tmp_path / "out" / "tests" / "catalog_item.spec.ts"
    pom_out.parent.mkdir(parents=True, exist_ok=True)
    spec_out.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["node", str(emitter_js), str(ir_path), str(pom_out), str(spec_out)],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        timeout=30,
    )
    assert res.returncode == 0, f"ts_emitter failed: {res.stderr}\n{res.stdout}"
    spec_text = spec_out.read_text(encoding="utf-8")
    assert r".toContainText(/\$\d+\.\d{2}/i" in spec_text, spec_text
    assert '.toContainText("")' not in spec_text

    # Negative check 1: ts_emitter refuses empty to_contain_text
    ir_empty = ir.model_copy(deep=True)
    ir_empty.spec_flow[1].assertion.expected_regex_pattern = None
    ir_empty.spec_flow[1].assertion.expected_value = ""
    ir_empty_path = tmp_path / "empty.ir.json"
    ir_empty_path.write_text(ir_empty.model_dump_json(indent=2), encoding="utf-8")
    res_empty = subprocess.run(
        ["node", str(emitter_js), str(ir_empty_path), str(tmp_path / "emptyPage.ts"), str(tmp_path / "empty.spec.ts")],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        timeout=30,
    )
    assert res_empty.returncode != 0, "ts_emitter should reject empty toContainText('')"

    # Negative check 2: ast_validator rejects toContainText("")
    bad_spec = tmp_path / "tests" / "bad_empty.spec.ts"
    bad_spec.parent.mkdir(parents=True, exist_ok=True)
    bad_spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('vacuous', async ({ page }) => {\n"
        "  await expect(page.getByRole('heading', { name: 'Title' })).toContainText('');\n"
        "});\n",
        encoding="utf-8",
    )
    res_ast = subprocess.run(
        ["node", str(ast_js), str(bad_spec)],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        timeout=30,
    )
    assert res_ast.returncode != 0
    combined = (res_ast.stdout + "\n" + res_ast.stderr)
    assert "No Empty Text Assertions" in combined, combined


# ── Fix 2: Hash-fragment URL normalization for deferred workflows ───────────
def test_normalize_deferred_url_handles_hash_fragments_and_trailing_slashes():
    from main_v5 import _normalize_deferred_url

    assert _normalize_deferred_url("https://spa.example.test/app/#/") == _normalize_deferred_url(
        "https://spa.example.test/app/"
    )
    assert _normalize_deferred_url("https://SPA.Example.Test/app/#route/1") == _normalize_deferred_url(
        "https://spa.example.test/app"
    )
    assert _normalize_deferred_url("https://spa.example.test/app?tab=1#top") == _normalize_deferred_url(
        "https://spa.example.test/app/?tab=1"
    )
    assert _normalize_deferred_url("https://spa.example.test/a") != _normalize_deferred_url(
        "https://spa.example.test/b"
    )


# ── Fix 3: Bounded browser_navigate timeout recovers via snapshot ───────────
def test_explorer_initial_navigate_timeout_recovers_via_snapshot():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    async def _run():
        mock_mcp = MagicMock()
        mock_mcp.list_tools = AsyncMock(return_value=[])
        mock_mcp.reset_console_errors = MagicMock()
        mock_mcp.reset_network_errors = MagicMock()
        mock_mcp.console_errors = []
        mock_mcp.network_errors = []

        async def _fake_call_tool(name, args=None):
            if name == "browser_navigate":
                raise asyncio.TimeoutError()
            return ""

        mock_mcp.call_tool = AsyncMock(side_effect=_fake_call_tool)
        runner = FlowExplorerV2Runner(mcp=mock_mcp, base_url="https://slow-ads.example.test/app")

        fake_state = MagicMock()
        fake_state.url = "https://slow-ads.example.test/app"
        fake_state.snapshot = '- heading "Workspace" [ref=e1]\n- button "Create" [ref=e2]'
        fake_state.rendered_text = "Workspace Create"
        fake_state.http_status = 200
        fake_state.page_title = "Workspace"
        fake_state.controls = [{"id": 1, "ref": "e2", "role": "button", "name": "Create"}]

        with patch("agents.explorer_v2.runner.LosslessPerception") as MockPerc:
            perc_inst = MockPerc.return_value
            perc_inst.observe = AsyncMock(return_value=fake_state)
            res = await runner.run(
                module="https://slow-ads.example.test/app",
                intent="Verify Workspace heading is visible",
                max_actions=0,
                timeout_s=20,
            )
        # Recovered from navigate TimeoutError via observe() without INFRA_ERROR or empty snapshot
        assert perc_inst.observe.await_count >= 1
        assert res.get("initial_snapshot") == fake_state.snapshot
        assert "INFRA_ERROR" not in str(res.get("gap_reason") or "")

    asyncio.run(_run())


# ── Closed-modal ACTION_ECHO toHaveValue guard (no after_control_states) ────
def test_closed_modal_with_matching_table_headers_emits_zero_to_have_value():
    """When a modal closes after submit and after_control_states is absent, table column
    headers/cells matching closed input labels/values must NEVER trigger toHaveValue(),
    while the created table cell assertion is preserved."""
    from schemas.test_plan_ir import AssertionKind
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    modal_snap = (
        '- dialog "Create Entry" [ref=d1]:\n'
        '  - textbox "Given Name" [ref=e1]\n'
        '  - textbox "Family Name" [ref=e2]\n'
        '  - textbox "Compensation" [ref=e3]\n'
        '  - textbox "Division" [ref=e4]\n'
        '  - button "Submit" [ref=e5]\n'
    )
    table_snap = (
        '- main:\n'
        '  - textbox "Type to search" [ref=s1]\n'
        '  - table:\n'
        '    - rowgroup:\n'
        '      - row "Given Name Family Name Compensation Division":\n'
        '        - columnheader "Given Name"\n'
        '        - columnheader "Family Name"\n'
        '        - columnheader "Compensation"\n'
        '        - columnheader "Division"\n'
        '    - rowgroup:\n'
        '      - row "Nadia Patel 92000 Platform":\n'
        '        - cell "Nadia"\n'
        '        - cell "Patel"\n'
        '        - cell "92000"\n'
        '        - cell "Platform"\n'
    )
    trace = {
        "final_url": "https://app.example.test/directory",
        "actions": [
            {
                "sequence": 1,
                "action": {"action": "type", "text": "Nadia"},
                "target": {"role": "textbox", "name": "Given Name", "ref": "e1"},
                "before_url": "https://app.example.test/directory",
                "after_url": "https://app.example.test/directory",
                "before_snapshot": modal_snap,
                "after_snapshot": modal_snap,
            },
            {
                "sequence": 2,
                "action": {"action": "type", "text": "Patel"},
                "target": {"role": "textbox", "name": "Family Name", "ref": "e2"},
                "before_url": "https://app.example.test/directory",
                "after_url": "https://app.example.test/directory",
                "before_snapshot": modal_snap,
                "after_snapshot": modal_snap,
            },
            {
                "sequence": 3,
                "action": {"action": "type", "text": "92000"},
                "target": {"role": "textbox", "name": "Compensation", "ref": "e3"},
                "before_url": "https://app.example.test/directory",
                "after_url": "https://app.example.test/directory",
                "before_snapshot": modal_snap,
                "after_snapshot": modal_snap,
            },
            {
                "sequence": 4,
                "action": {"action": "type", "text": "Platform"},
                "target": {"role": "textbox", "name": "Division", "ref": "e4"},
                "before_url": "https://app.example.test/directory",
                "after_url": "https://app.example.test/directory",
                "before_snapshot": modal_snap,
                "after_snapshot": modal_snap,
            },
            {
                "sequence": 5,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Submit", "ref": "e5"},
                "before_url": "https://app.example.test/directory",
                "after_url": "https://app.example.test/directory",
                "before_snapshot": modal_snap,
                "after_snapshot": table_snap,
                # Deliberately omit after_control_states (empty/absent) to test fail-closed behavior
            },
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="directory",
        class_name="DirectoryPage",
        test_title="Fill Given Name 'Nadia', Family Name 'Patel', Compensation '92000', Division 'Platform', click 'Submit', and verify 'Nadia' appears in the table.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify 'Nadia' appears in the table", "assertion_required": True}],
        base_url="https://app.example.test/directory",
    )
    assertions = [s.assertion for s in plan.spec_flow if s.step_type == "assertion" and s.assertion]
    to_have_vals = [a for a in assertions if a.kind == AssertionKind.TO_HAVE_VALUE]
    assert to_have_vals == [], f"Closed modal inputs should not emit toHaveValue: {[a.description for a in to_have_vals]}"
    assert any(
        a.kind in (AssertionKind.TO_CONTAIN_TEXT, AssertionKind.TO_HAVE_TEXT, AssertionKind.TO_BE_VISIBLE)
        and "nadia" in f"{a.description} {a.expected_value or ''} {a.target_property or ''}".lower()
        for a in assertions
    ), f"Expected created cell assertion for 'Nadia', got: {[a.description for a in assertions]}"


# ── L2 Fix 1: Session-wide ref history for multi-page grounding ─────────────
def test_ground_checklist_evidence_accepts_earlier_turn_ref_and_rejects_fabricated():
    from agents.explorer_v2.ledger import GoalChecklistItem, ground_checklist_evidence

    checklist_valid = [
        GoalChecklistItem(
            requirement="Submit form on previous page",
            status="done",
            action_steps=[],
            evidence_refs=["r_turn2_submit"],
        ),
        GoalChecklistItem(
            requirement="Verify confirmation heading on current page",
            status="done",
            action_steps=[],
            evidence_refs=["r_turn5_confirm"],
        ),
    ]
    ungrounded = ground_checklist_evidence(
        checklist_valid,
        snapshot='- heading "Confirmed" [ref=r_turn5_confirm]',
        current_url="https://app.example.test/confirmed",
        executed_actions=[{"sequence": 1, "action": "click"}],
        rendered_refs={"r_turn5_confirm"},
        seen_refs={"r_turn2_submit", "r_turn5_confirm"},
    )
    assert ungrounded == [], f"Valid ref from Turn 2 should pass via seen_refs: {ungrounded}"

    checklist_fake = [
        GoalChecklistItem(
            requirement="Submit form on previous page",
            status="done",
            action_steps=[],
            evidence_refs=["r_never_rendered_999"],
        ),
    ]
    ungrounded_fake = ground_checklist_evidence(
        checklist_fake,
        snapshot='- heading "Confirmed" [ref=r_turn5_confirm]',
        current_url="https://app.example.test/confirmed",
        executed_actions=[{"sequence": 1, "action": "click"}],
        rendered_refs={"r_turn5_confirm"},
        seen_refs={"r_turn2_submit", "r_turn5_confirm"},
    )
    assert len(ungrounded_fake) == 1
    assert "r_never_rendered_999" in ungrounded_fake[0]


# ── L2 Fix 2: Masked/overwritten input values never emit visible-text assert ─
def test_overwritten_masked_input_literal_not_emitted_as_visible_text_assertion():
    from schemas.test_plan_ir import AssertionKind
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    snap_initial = (
        '- main:\n'
        '  - textbox "User" [ref=e1]\n'
        '  - textbox "Secret" [ref=e2]\n'
        '  - button "Sign In" [ref=e3]\n'
    )
    snap_bad_pass = (
        '- main:\n'
        '  - textbox "User" [ref=e1]: demo_acct\n'
        '  - textbox "Secret" [ref=e2]: bad_token_xyz\n'
        '  - button "Sign In" [ref=e3]\n'
        '  - alert: Invalid credentials\n'
    )
    snap_final = (
        '- main:\n'
        '  - heading "Order Complete" [ref=e9]\n'
    )
    trace = {
        "final_url": "https://app.example.test/complete",
        "actions": [
            {
                "sequence": 1,
                "action": {"action": "type", "text": "bad_token_xyz"},
                "target": {"role": "textbox", "name": "Secret", "ref": "e2"},
                "before_url": "https://app.example.test/login",
                "after_url": "https://app.example.test/login",
                "before_snapshot": snap_initial,
                "after_snapshot": snap_bad_pass,
            },
            {
                "sequence": 2,
                "action": {"action": "type", "text": "good_token_abc"},
                "target": {"role": "textbox", "name": "Secret", "ref": "e2"},
                "before_url": "https://app.example.test/login",
                "after_url": "https://app.example.test/login",
                "before_snapshot": snap_bad_pass,
                "after_snapshot": snap_initial,
            },
            {
                "sequence": 3,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Sign In", "ref": "e3"},
                "before_url": "https://app.example.test/login",
                "after_url": "https://app.example.test/complete",
                "before_snapshot": snap_initial,
                "after_snapshot": snap_final,
            },
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="auth_recovery",
        class_name="AuthRecoveryPage",
        test_title="Try Secret 'bad_token_xyz', then replace with 'good_token_abc', click Sign In, and verify 'Order Complete'.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify 'Order Complete'", "assertion_required": True}],
        base_url="https://app.example.test/login",
    )
    bad_asserts = [
        s.assertion
        for s in plan.spec_flow
        if s.step_type == "assertion"
        and s.assertion
        and "bad_token_xyz" in f"{s.assertion.description} {s.assertion.expected_value or ''} {s.assertion.target_property or ''}".lower()
    ]
    assert bad_asserts == [], f"Typed/overwritten input value must not become a visible-text assertion: {[a.description for a in bad_asserts]}"


# ── L2 Fix 3: Dynamic exploration timeout scaling with hard ceiling ─────────
def test_compute_effective_explore_timeout_scales_with_ceiling():
    from agents.explorer_v2.runner import compute_effective_explore_timeout

    # Short unit-test timeout stays untouched
    assert compute_effective_explore_timeout(20.0, "a, b, c", actions_executed=12) == (20.0, 20.0)

    # Simple short workflow uses base 360s soft timeout with 540s hard ceiling
    soft_simple, hard_simple = compute_effective_explore_timeout(360.0, "Open page and verify heading", actions_executed=2)
    assert soft_simple == 360.0
    assert hard_simple == 540.0

    # Complex multi-step (10+ action) workflow gets grace headroom but stays <= hard ceiling
    long_goal = "step 1, step 2, step 3, step 4, step 5, step 6, step 7, step 8, then verify final"
    soft_long, hard_long = compute_effective_explore_timeout(360.0, long_goal, actions_executed=12)
    assert soft_long > 360.0
    assert soft_long <= hard_long <= 660.0


# ── Replay Fix 1: Controls outside <main> never get wrapped in getByRole('main')
def test_controls_outside_main_landmark_do_not_emit_main_container_scope():
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    snap_before = (
        '- banner [ref=b1]:\n'
        '  - combobox "Sort order" [ref=c1]:\n'
        '    - option "Alpha" [selected]\n'
        '    - option "Price"\n'
        '- main [ref=m1]:\n'
        '  - heading "Catalog" [ref=h1]\n'
    )
    snap_after = (
        '- banner [ref=b1]:\n'
        '  - combobox "Sort order" [ref=c1]:\n'
        '    - option "Alpha"\n'
        '    - option "Price" [selected]\n'
        '- main [ref=m1]:\n'
        '  - heading "Catalog" [ref=h1]\n'
    )
    trace = {
        "final_url": "https://app.example.test/catalog",
        "actions": [
            {
                "sequence": 1,
                "action": {"action": "select", "option_value": "Price"},
                "target": {"role": "combobox", "name": "Sort order", "ref": "c1"},
                "before_url": "https://app.example.test/catalog",
                "after_url": "https://app.example.test/catalog",
                "before_snapshot": snap_before,
                "after_snapshot": snap_after,
                "before_control_states": [
                    {"role": "combobox", "accessible_name": "Sort order", "dom_value": "alpha", "visible": True}
                ],
                "after_control_states": [
                    {"role": "combobox", "accessible_name": "Sort order", "dom_value": "price", "visible": True}
                ],
            }
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="catalog",
        class_name="CatalogPage",
        test_title="Select 'Price' in Sort order",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Sort by Price", "assertion_required": True}],
        base_url="https://app.example.test/catalog",
    )
    sort_locs = [l for l in plan.locators if l.value and "sort order" in l.value.lower()]
    assert sort_locs, "Expected a locator for 'Sort order'"
    for loc in sort_locs:
        assert not (loc.container and loc.container.role == "main"), (
            f"Control inside <banner> must never be scoped under getByRole('main'): {loc}"
        )


# ── Replay Fix 2: Parameterize dynamic numeric & UUID entity IDs in toHaveURL ─
def test_parameterize_url_route_regex_generalizes_numeric_and_uuid_ids():
    import re
    from utils.ir_compiler import _parameterize_url_route_regex

    num_pat = _parameterize_url_route_regex("/api/records/detail/267")
    assert re.search(num_pat, "/api/records/detail/268", re.I)
    assert re.search(num_pat, "/api/records/detail/99999", re.I)
    assert not re.search(num_pat, "/api/other/detail/268", re.I)

    uuid_pat = _parameterize_url_route_regex("/orders/550e8400-e29b-41d4-a716-446655440000/summary")
    assert re.search(uuid_pat, "/orders/123e4567-e89b-12d3-a456-426614174000/summary", re.I)
    assert not re.search(uuid_pat, "/orders/123e4567-e89b-12d3-a456-426614174000/delete", re.I)

    static_pat = _parameterize_url_route_regex("/checkout-complete.html")
    assert re.search(static_pat, "/checkout-complete.html", re.I)
    assert not re.search(static_pat, "/checkout-step-one.html", re.I)


# ── Replay Fix 4: ActiveHealer hard wall-clock budget cap ───────────────────
def test_active_healer_wall_clock_budget_cap_present():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "main_v5.py").read_text(encoding="utf-8")
    assert "QA_HEALER_MAX_WALL_S" in src
    assert "active_healer_budget_exceeded" in src
    assert "active_healer_identical_error_bailout" in src
