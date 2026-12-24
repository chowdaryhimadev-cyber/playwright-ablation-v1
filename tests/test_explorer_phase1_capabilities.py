"""Unit tests for Explorer v2 Structured DOM Context, Working-Memory Brain, and Mechanical Guards.

100% synthetic, site-agnostic fixtures.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from agents.explorer_v2.ledger import (
    GoalChecklistItem,
    LastActionOutcome,
    NextActionSpec,
    PageUnderstanding,
    WorkingMemoryDecision,
    extract_goal_clauses,
    extract_goal_quoted_literals,
    ground_checklist_evidence,
)
from agents.explorer_v2.perception import (
    LosslessPerception,
    ObservedState,
    compact_delta_summary,
    extract_scope_context_map,
    has_active_transition_signals,
    serialize_structured_page_context,
)
from agents.explorer_v2.runner import ExplorerV2Decision, FlowExplorerV2Runner
from agents.explorer_v2.tool_guards import ToolGuards


# ---------------------------------------------------------------------------
# 1. Structured DOM Context: Priority Order, (CURRENT PAGE), Scoping, Div-Soup
# ---------------------------------------------------------------------------


def test_structured_page_context_priority_current_page_and_scoping():
    aria = "\n".join([
        '- navigation "Top Bar":',
        '  - link "Home" [ref=e1]:',
        '    - /url: /',
        '  - link "Catalog" [ref=e2]:',
        '    - /url: /catalog',
        '  - link "Cart (0)" [ref=e3]:',
        '    - /url: /cart',
        '- main:',
        '  - heading "Featured Items" [level=1]',
        '  - article "Item Card A":',
        '    - heading "Widget Alpha" [level=2]',
        '    - button "Add Item" [ref=e4]',
        '  - article "Item Card B":',
        '    - heading "Widget Beta" [level=2]',
        '    - button "Add Item" [ref=e5]',
        '- dialog "Confirm Selection":',
        '  - heading "Confirm Selection" [level=2]',
        '  - textbox "Quantity" [ref=e6]',
        '  - button "Confirm" [ref=e7]',
        '- contentinfo:',
        '  - link "Privacy" [ref=e8]:',
        '    - /url: /privacy',
        '  - link "Terms" [ref=e9]:',
        '    - /url: /terms',
    ])

    scope_map = extract_scope_context_map(aria)
    assert scope_map["e4"]["container_role"] == "article"
    assert scope_map["e4"]["container_name"] == "Item Card A"
    assert scope_map["e5"]["container_name"] == "Item Card B"
    assert scope_map["e7"]["container_role"] == "dialog"
    assert scope_map["e7"]["container_name"] == "Confirm Selection"

    out, out_scope = serialize_structured_page_context(
        aria,
        current_url="https://shop.example.test/catalog/",
        page_title="Shop Catalog",
        last_change="Navigated to /catalog",
        workflow_goal="Add Widget Alpha to cart",
        max_chars=1200,
    )
    assert out_scope["e4"]["container_name"] == "Item Card A"
    assert "PAGE_STATE:" in out
    assert "active_overlay: Confirm Selection" in out
    assert "last_change: Navigated to /catalog" in out
    # Dialog has 100% priority over main content and appears first
    assert "[DIALOG / MODAL]" in out
    assert out.index("[DIALOG / MODAL]") < out.index("[MAIN CONTENT]")
    assert 'button "Confirm" [ref=e7]' in out
    # Automatic (CURRENT PAGE) tagging on /catalog link (trailing slash normalized)
    assert 'link "Catalog" [ref=e2]: (CURRENT PAGE)' in out or 'link "Catalog" [ref=e2] (CURRENT PAGE)' in out
    assert 'link "Cart (0)" [ref=e3]: (CURRENT PAGE)' not in out
    assert 'link "Cart (0)" [ref=e3] (CURRENT PAGE)' not in out
    # Inline container scoping preserved
    assert "[in: Item Card A]" in out
    assert "[in: Item Card B]" in out
    # Footer collapsed when goal does not mention footer
    assert "[FOOTER]" in out
    assert "2 links omitted" in out


def test_structured_page_context_div_soup_fallback_without_landmarks():
    div_soup = "\n".join([
        "- generic:",
        '  - heading "Plain App" [level=1]',
        '  - textbox "Search Query" [ref=e1]',
        '  - button "Run Search" [ref=e2]',
        '  - generic: "Results ready"',
    ])
    out, _ = serialize_structured_page_context(
        div_soup,
        current_url="https://plain.example.test/app",
        page_title="Plain App",
        workflow_goal="Search for alpha",
    )
    assert "[MAIN CONTENT]" in out
    assert 'textbox "Search Query" [ref=e1]' in out
    assert 'button "Run Search" [ref=e2]' in out
    assert "[DIALOG / MODAL]" not in out


# ---------------------------------------------------------------------------
# 2. Working-Memory Brain: Grounded Exit vs. Ungrounded Rejection + Contractions
# ---------------------------------------------------------------------------


def test_quoted_literal_extraction_preserves_contractions_and_apostrophes():
    goal = "Click the 'Remove' button and verify 'It's gone!' is visible, then click 'Enable' and verify 'It's enabled!' is visible."
    lits = extract_goal_quoted_literals(goal)
    assert lits == ["Remove", "It's gone!", "Enable", "It's enabled!"]

    clauses = extract_goal_clauses(goal)
    all_clause_lits = [lit for c in clauses for lit in c["quoted_literals"]]
    assert "It's gone!" in all_clause_lits
    assert "It's enabled!" in all_clause_lits
    assert all("is visible, then click" not in lit for lit in all_clause_lits)


def test_structured_page_context_prioritizes_newly_added_delta_lines_under_truncation():
    rows = [f'  - row "Existing Row {i}":\n    - cell "Existing Item {i}" [ref=e{i}]' for i in range(1, 35)]
    rows.append('  - row "New Row":\n    - cell "Newly Added Record" [ref=e99]')
    aria = "- main:\n" + "\n".join(rows)

    out, _ = serialize_structured_page_context(
        aria,
        current_url="https://app.example.test/table",
        page_title="Records Table",
        last_change='In-place DOM change: AFTER [- cell "Newly Added Record"]',
        delta_lines=['- cell "Newly Added Record" [ref=e99]'],
        max_chars=900,
    )
    assert 'cell "Newly Added Record"' in out
    assert "more lines omitted" in out


def test_ground_checklist_evidence_rejects_hallucinated_done_items():
    snapshot = '- main:\n  - heading "Quarterly Summary" [level=2] [ref=e10]\n  - paragraph [ref=e11]: It\'s ready!\n'
    rendered = "Quarterly Summary\nIt's ready!"
    rendered_refs = {"e10", "e11"}
    executed = [
        {"action": {"action": "click"}, "target": {"role": "link", "name": "Reports"}},
    ]

    # Valid evidence_refs + action_steps pass regardless of ARIA flags/formatting
    missing = ground_checklist_evidence(
        [
            GoalChecklistItem(requirement="Open Reports", status="done", action_steps=[1], note="Clicked Reports"),
            GoalChecklistItem(requirement="Verify Quarterly Summary", status="done", evidence_refs=["e10"], note="Heading visible"),
            GoalChecklistItem(requirement="Verify status text", status="done", evidence_refs=["e11"]),
        ],
        snapshot=snapshot,
        rendered_text=rendered,
        current_url="https://app.example.test/reports",
        executed_actions=executed,
        rendered_refs=rendered_refs,
    )
    assert missing == []

    # Fabricated evidence_refs MUST fail closed
    missing_ref = ground_checklist_evidence(
        [
            GoalChecklistItem(requirement="Verify confirmation banner", status="done", evidence_refs=["e999"]),
        ],
        snapshot=snapshot,
        rendered_text=rendered,
        current_url="https://app.example.test/reports",
        executed_actions=executed,
        rendered_refs=rendered_refs,
    )
    assert len(missing_ref) == 1
    assert "e999" in missing_ref[0]

    # Non-existent or failed action_steps MUST fail closed
    missing_step = ground_checklist_evidence(
        [
            GoalChecklistItem(requirement="Submit form", status="done", action_steps=[5]),
        ],
        snapshot=snapshot,
        rendered_text=rendered,
        current_url="https://app.example.test/reports",
        executed_actions=executed,
        rendered_refs=rendered_refs,
    )
    assert len(missing_step) == 1
    assert "5" in missing_step[0]

    # Zero proof pointers MUST fail closed
    missing_empty = ground_checklist_evidence(
        [
            GoalChecklistItem(requirement="Empty proof rejected", status="done", note="Just a note without IDs"),
        ],
        snapshot=snapshot,
        rendered_text=rendered,
        current_url="https://app.example.test/reports",
        executed_actions=executed,
        rendered_refs=rendered_refs,
    )
    assert len(missing_empty) == 1
    assert "Missing structured proof" in missing_empty[0]


@pytest.mark.asyncio
async def test_working_memory_grounded_exit_and_ungrounded_rejection(monkeypatch):
    state0 = ObservedState(
        url="https://app.example.test/home",
        snapshot='- main:\n  - article "Reports Card":\n    - link "Reports" [ref=e1]\n',
        rendered_text="Home\nReports",
        controls=[{"id": 0, "role": "link", "name": "Reports", "ref": "e1", "disabled": False}],
        scope_context_by_ref={"e1": {"container_role": "article", "container_name": "Reports Card"}},
    )
    state1 = ObservedState(
        url="https://app.example.test/reports",
        snapshot='- main:\n  - heading "Quarterly Summary" [level=2] [ref=e2]\n  - text: "It\'s ready!"\n',
        rendered_text="Quarterly Summary\nIt's ready!",
        controls=[{"id": 0, "role": "button", "name": "Delete Report", "ref": "e3", "disabled": False}],
        scope_context_by_ref={"e3": {"container_role": "main", "container_name": ""}},
    )

    prompts: list[str] = []
    decisions = iter([
        # Turn 1: hallucinated completion on /home with fabricated ref e999 -> must be rejected with UNGROUNDED_EVIDENCE
        WorkingMemoryDecision(
            page_understanding=PageUnderstanding(page_kind="Home", key_visible_facts=["Reports link"]),
            goal_checklist=[
                GoalChecklistItem(requirement="Open Reports", status="done", evidence_refs=["e999"]),
            ],
            last_action_outcome=LastActionOutcome(status="none", detail="Initial"),
            all_requirements_met=True,
            next_action=None,
        ),
        # Turn 2: click Reports by ref
        WorkingMemoryDecision(
            page_understanding=PageUnderstanding(page_kind="Home", key_visible_facts=["Reports link"]),
            goal_checklist=[
                GoalChecklistItem(requirement="Open Reports", status="pending"),
                GoalChecklistItem(requirement="Verify Quarterly Summary", status="pending"),
            ],
            last_action_outcome=LastActionOutcome(status="no_effect", detail="Need to open Reports"),
            all_requirements_met=False,
            next_action=NextActionSpec(
                type="click",
                ref="e1",
                expected_effect="Navigates to /reports showing Quarterly Summary",
            ),
        ),
        # Turn 3: grounded read-only exit using valid action_steps + evidence_refs without clicking Delete Report
        WorkingMemoryDecision(
            page_understanding=PageUnderstanding(page_kind="Reports", key_visible_facts=["Quarterly Summary", "It's ready!"]),
            goal_checklist=[
                GoalChecklistItem(requirement="Open Reports", status="done", action_steps=[1], note="Opened /reports"),
                GoalChecklistItem(requirement="Verify Quarterly Summary", status="done", evidence_refs=["e2"]),
            ],
            last_action_outcome=LastActionOutcome(status="succeeded", detail="Navigated to /reports"),
            all_requirements_met=True,
            next_action=None,
        ),
    ])

    async def _fake_decide(self, prompt: str):
        prompts.append(prompt)
        return next(decisions)

    class _FakeMCP:
        async def call_tool(self, tool, args):
            return ""

    monkeypatch.setattr(FlowExplorerV2Runner, "_request_decision", _fake_decide)
    monkeypatch.setattr(LosslessPerception, "observe", AsyncMock(return_value=state0))
    monkeypatch.setattr(LosslessPerception, "execute_action", AsyncMock(return_value=(state1, True)))

    runner = FlowExplorerV2Runner(_FakeMCP(), "https://app.example.test")
    res = await runner.run(
        module="https://app.example.test/home",
        intent="Open 'Reports' and verify 'Quarterly Summary' and 'It's ready!' are visible.",
        max_actions=6,
    )
    assert res["status"] == "observed"
    assert len(res["actions"]) == 1
    assert res["actions"][0]["scope_context"]["container_role"] == "article"
    assert res["actions"][0]["scope_context"]["container_name"] == "Reports Card"
    # Turn 2 received UNGROUNDED_EVIDENCE feedback from Turn 1
    assert "UNGROUNDED_EVIDENCE" in prompts[1]
    # Turn 3 received previous_goal_checklist and previous_expected_effect from Turn 2
    assert "previous_goal_checklist" in prompts[2]
    assert "Navigates to /reports showing Quarterly Summary" in prompts[2]


# ---------------------------------------------------------------------------
# 3. Mechanical 2-Strike Zero-Delta Circuit Breaker
# ---------------------------------------------------------------------------


def test_zero_delta_circuit_breaker_blocks_after_two_empty_deltas_and_allows_mutating_clicks():
    guards = ToolGuards("https://shop.example.test")
    btn = {"role": "button", "name": "Add Item", "ref": "e2"}
    url = "https://shop.example.test/catalog"

    # Valid in-place mutations (delta_non_empty=True) must NOT trip the circuit breaker
    for _ in range(3):
        dec = guards.before_tool_call("click", btn, url)
        assert dec.allowed is True
        guards.record_action_delta("click", btn, url, delta_non_empty=True)

    # Now simulate 2 consecutive zero-delta clicks on the same (url, ref, action_type)
    assert guards.before_tool_call("click", btn, url).allowed is True
    guards.record_action_delta("click", btn, url, delta_non_empty=False)

    assert guards.before_tool_call("click", btn, url).allowed is True
    guards.record_action_delta("click", btn, url, delta_non_empty=False)

    # 3rd attempt on the same stuck (url, ref, action_type) must be blocked mechanically
    blocked = guards.before_tool_call("click", btn, url)
    assert blocked.allowed is False
    assert blocked.code == "ZERO_DELTA_CIRCUIT_BREAKER"


# ---------------------------------------------------------------------------
# 4. Dynamic DOM Settle & In-Place Mutation Delta Surfacing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_settle_post_action_returns_immediately_when_settled_and_polls_through_loading():
    assert has_active_transition_signals('- main:\n  - heading "Done"\n') is False
    assert has_active_transition_signals('- main:\n  - generic: Wait for it...\n') is True
    assert has_active_transition_signals('- main:\n  - button "Remove" [disabled]\n', clicked_target_name="Remove") is True
    assert has_active_transition_signals('- main:\n  - progressbar "Loading"\n') is True

    # Fast path: already settled -> 0 polls
    fast_mcp = AsyncMock()
    perc_fast = LosslessPerception(fast_mcp, "https://app.example.test")
    settled_in = ObservedState(
        url="https://app.example.test/ready",
        snapshot='- main:\n  - heading "Loaded"\n',
        rendered_text="Loaded",
        controls=[],
    )
    out_fast, polls_fast = await perc_fast.settle_post_action_snapshot(
        settled_in, "https://app.example.test/ready", max_wait_s=2.0, poll_interval_s=0.01
    )
    assert polls_fast == 0
    assert out_fast is settled_in
    assert fast_mcp.call_tool.await_count == 0

    # Transition path: loading -> settled -> settled (2 consecutive stable snapshots)
    snaps = iter([
        '- main:\n  - button "Remove" [disabled]\n  - generic: Wait for it...\n',
        '- main:\n  - button "Add"\n  - text: It\'s gone!\n',
        '- main:\n  - button "Add"\n  - text: It\'s gone!\n',
    ])

    class _AsyncMCP:
        async def call_tool(self, tool, args):
            if tool == "browser_snapshot":
                return next(snaps)
            return ""

    perc_async = LosslessPerception(_AsyncMCP(), "https://app.example.test")
    final_obs = ObservedState(
        url="https://app.example.test/async",
        snapshot='- main:\n  - button "Add"\n  - text: It\'s gone!\n',
        rendered_text="Add\nIt's gone!",
        controls=[],
    )
    perc_async.observe = AsyncMock(return_value=final_obs)  # type: ignore[method-assign]

    busy_in = ObservedState(
        url="https://app.example.test/async",
        snapshot='- main:\n  - button "Remove" [disabled]\n  - generic: Wait for it...\n',
        rendered_text="Wait for it...",
        controls=[],
    )
    out_settled, polls = await perc_async.settle_post_action_snapshot(
        busy_in,
        "https://app.example.test/async",
        clicked_target_name="Remove",
        max_wait_s=2.0,
        poll_interval_s=0.01,
    )
    assert polls == 3
    assert "It's gone!" in out_settled.snapshot


@pytest.mark.asyncio
async def test_in_place_mutation_delta_surfaces_before_after_and_advances(monkeypatch):
    before_snap = (
        '- navigation:\n  - link "0 Cart" [ref=e1]\n'
        '- main:\n  - heading "Widget Alpha"\n  - button "Add Item" [ref=e2]\n'
    )
    after_add_snap = (
        '- navigation:\n  - link "1 Cart" [ref=e1]\n'
        '- main:\n  - heading "Widget Alpha"\n  - button "Add Item" [ref=e2]\n'
    )
    cart_snap = '- main:\n  - heading "Your Cart"\n  - text: "Widget Alpha"\n'

    delta = compact_delta_summary(
        "https://shop.example.test/",
        "https://shop.example.test/",
        before_snap,
        after_add_snap,
    )
    assert "In-place DOM change" in delta
    assert 'link "0 Cart"' in delta
    assert 'link "1 Cart"' in delta

    state0 = ObservedState(
        url="https://shop.example.test/",
        snapshot=before_snap,
        rendered_text="0 Cart\nWidget Alpha\nAdd Item",
        controls=[
            {"id": 0, "role": "link", "name": "0 Cart", "ref": "e1", "disabled": False},
            {"id": 1, "role": "button", "name": "Add Item", "ref": "e2", "disabled": False},
        ],
    )
    state1 = ObservedState(
        url="https://shop.example.test/",
        snapshot=after_add_snap,
        rendered_text="1 Cart\nWidget Alpha\nAdd Item",
        controls=[
            {"id": 0, "role": "link", "name": "1 Cart", "ref": "e1", "disabled": False},
            {"id": 1, "role": "button", "name": "Add Item", "ref": "e2", "disabled": False},
        ],
    )
    state2 = ObservedState(
        url="https://shop.example.test/cart",
        snapshot=cart_snap,
        rendered_text="Your Cart\nWidget Alpha",
        controls=[],
    )

    prompts: list[str] = []
    decisions = iter([
        ExplorerV2Decision(action="click", target_id=1, reason="Add Widget Alpha", goal_achieved=False, is_request_satisfied=False),
        ExplorerV2Decision(action="click", target_id=0, reason="Open Cart to inspect", goal_achieved=False, is_request_satisfied=False),
        ExplorerV2Decision(action="finish", reason="Widget Alpha verified in Cart", goal_achieved=True, is_request_satisfied=True),
    ])
    exec_states = iter([(state1, True), (state2, True)])

    async def _fake_decide(self, prompt: str):
        prompts.append(prompt)
        return next(decisions)

    async def _fake_exec(self, *args, **kwargs):
        return next(exec_states)

    class _FakeMCP:
        async def call_tool(self, tool, args):
            return ""

    monkeypatch.setattr(FlowExplorerV2Runner, "_request_decision", _fake_decide)
    monkeypatch.setattr(LosslessPerception, "observe", AsyncMock(return_value=state0))
    monkeypatch.setattr(LosslessPerception, "execute_action", _fake_exec)

    runner = FlowExplorerV2Runner(_FakeMCP(), "https://shop.example.test/")
    res = await runner.run(
        module="https://shop.example.test/",
        intent="Add 'Widget Alpha' to the cart, open the Cart page, and verify 'Widget Alpha' is listed.",
        max_actions=6,
    )
    assert res["status"] == "observed"
    assert len(prompts) == 3
    assert "In-place DOM change" in prompts[1]
    assert 'link \\"1 Cart\\"' in prompts[1] or 'link "1 Cart"' in prompts[1]
