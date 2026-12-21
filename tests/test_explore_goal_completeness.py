"""Unit tests for Stage 1.6 Explore Goal Completeness & Enter-to-Submit Recovery."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from agents.explorer_v2.ledger import (
    ExplorerV2Decision,
    decompose_workflow_milestones,
    detect_overwritten_type_without_submit,
    extract_goal_clauses,
    extract_goal_quoted_literals,
    verify_finish_evidence,
)
from agents.explorer_v2.runner import FlowExplorerV2Runner, SYSTEM_PROMPT


class _FakeMCP:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool_name: str, args: dict[str, Any] | None = None) -> Any:
        payload = dict(args or {})
        self.calls.append((tool_name, payload))
        return await self._handler(tool_name, payload)


# ---------------------------------------------------------------------------
# Invariant 1: Multi-clause + Quoted-Literal Finish Gate (unlisted domain verbs)
# ---------------------------------------------------------------------------


def test_decompose_and_extract_clauses_without_hardcoded_verb_list():
    goal = (
        "Transfer '750' to savings, archive 'Draft Q4', and redeem 'SAVE20' voucher, "
        "then verify 'Voucher Applied' is shown."
    )
    clauses = extract_goal_clauses(goal)
    action_clauses = [c["clause"] for c in clauses if not c["is_verify"]]
    assert any("Transfer '750'" in c for c in action_clauses)
    assert any("archive 'Draft Q4'" in c for c in action_clauses)
    assert any("redeem 'SAVE20'" in c for c in action_clauses)

    lits = extract_goal_quoted_literals(goal)
    assert lits == ["750", "Draft Q4", "SAVE20", "Voucher Applied"]

    milestones = decompose_workflow_milestones(goal)
    assert len(milestones) == 3
    assert any("750" in m.clause for m in milestones)
    assert any("Draft Q4" in m.clause for m in milestones)
    assert any("SAVE20" in m.clause for m in milestones)


def test_runner_rejects_premature_finish_and_accepts_after_all_clauses_executed():
    goal = "Transfer '750' to savings, then redeem 'SAVE20' voucher and verify 'Redeemed' is shown."
    state = {"transferred": False, "redeemed": False}

    snap_0 = (
        "- Page URL: https://wallet.example.test/\n"
        "```yaml\n"
        '- textbox "Amount" [ref=e1]\n'
        '- button "Transfer" [ref=e2]\n'
        '- textbox "Voucher Code" [ref=e3]\n'
        '- button "Redeem" [ref=e4]\n'
        "```"
    )
    snap_1 = snap_0 + '\n- status: "Transferred 750"'
    snap_2 = snap_1 + '\n- status: "Redeemed SAVE20"'

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_navigate":
            return "ok"
        if tool_name == "browser_click":
            if args.get("target") == "e2":
                state["transferred"] = True
            elif args.get("target") == "e4":
                state["redeemed"] = True
            return "ok"
        if tool_name == "browser_type":
            return "ok"
        if tool_name == "browser_snapshot":
            if state["redeemed"]:
                return snap_2
            if state["transferred"]:
                return snap_1
            return snap_0
        if tool_name == "browser_evaluate":
            return json.dumps({"values": {}, "invalid": {}, "loading": False, "network_busy": False})
        return ""

    prompts_seen: list[str] = []
    decisions = iter([
        ExplorerV2Decision(action="type", target_id=0, text="750", reason="Enter transfer amount"),
        ExplorerV2Decision(action="click", target_id=1, reason="Click Transfer"),
        # Premature finish after clause 1 only — MUST be rejected with missing 'SAVE20' hint!
        ExplorerV2Decision(
            action="finish",
            goal_achieved=True,
            is_request_satisfied=True,
            success=True,
            reason="Done after transfer",
        ),
        # Now execute the remaining clause after feedback
        ExplorerV2Decision(action="type", target_id=2, text="SAVE20", reason="Enter voucher code"),
        ExplorerV2Decision(action="click", target_id=3, reason="Click Redeem"),
        ExplorerV2Decision(
            action="finish",
            goal_achieved=True,
            is_request_satisfied=True,
            success=True,
            reason="Transfer and redeem both verified",
        ),
    ])

    async def decide(prompt: str, schema: dict[str, Any]) -> ExplorerV2Decision:
        prompts_seen.append(prompt)
        return next(decisions)

    runner = FlowExplorerV2Runner(_FakeMCP(handler), "https://wallet.example.test/", decision_fn=decide)
    result = asyncio.run(runner.run("https://wallet.example.test/", goal))

    assert result["status"] == "observed"
    assert len(result["actions"]) == 4
    # Prompt after premature finish must explicitly name the uncovered literal 'SAVE20'
    assert any("PREMATURE_FINISH_REJECTED" in p and "SAVE20" in p for p in prompts_seen)


def test_runner_forces_gap_when_premature_finish_never_executes_missing_clause():
    goal = "Archive 'Draft Q4', then redeem 'SAVE20' voucher."
    snap = (
        "- Page URL: https://wallet.example.test/\n"
        "```yaml\n"
        '- button "Archive Draft Q4" [ref=e1]\n'
        '- textbox "Voucher" [ref=e2]\n'
        "```"
    )
    archived = {"done": False}

    async def handler(tool_name: str, args: dict[str, Any]) -> Any:
        if tool_name == "browser_click" and args.get("target") == "e1":
            archived["done"] = True
            return "ok"
        if tool_name == "browser_snapshot":
            return snap + ('\n- status: "Archived Draft Q4"' if archived["done"] else "")
        if tool_name == "browser_evaluate":
            return json.dumps({"values": {}, "invalid": {}, "loading": False, "network_busy": False})
        return "ok"

    # LLM executes Archive Draft Q4, then keeps calling finish 4 times without ever redeeming 'SAVE20'
    decisions = iter([
        ExplorerV2Decision(action="click", target_id=0, reason="Archive Draft Q4"),
        ExplorerV2Decision(action="finish", goal_achieved=True, is_request_satisfied=True, success=True, reason="Done 1"),
        ExplorerV2Decision(action="finish", goal_achieved=True, is_request_satisfied=True, success=True, reason="Done 2"),
        ExplorerV2Decision(action="finish", goal_achieved=True, is_request_satisfied=True, success=True, reason="Done 3"),
        ExplorerV2Decision(action="finish", goal_achieved=True, is_request_satisfied=True, success=True, reason="Done 4"),
    ])

    async def decide(prompt: str, schema: dict[str, Any]) -> ExplorerV2Decision:
        return next(decisions)

    runner = FlowExplorerV2Runner(_FakeMCP(handler), "https://wallet.example.test/", decision_fn=decide)
    result = asyncio.run(runner.run("https://wallet.example.test/", goal))

    assert result["status"] == "gap"
    assert "SAVE20" in (result.get("gap") or "")


def test_verify_finish_evidence_flags_uncovered_unquoted_clause():
    goal = "Search records for 'alpha', open the Category filter menu, and open the first matching record."
    actions_missing_filter = [
        {
            "action": {"action": "type", "text": "alpha", "submit": True},
            "target": {"role": "searchbox", "name": "Search records"},
            "before_url": "https://app.test/records",
            "after_url": "https://app.test/records",
        },
        {
            "action": {"action": "click"},
            "target": {"role": "link", "name": "Alpha Record #1"},
            "before_url": "https://app.test/records",
            "after_url": "https://app.test/records/1",
        },
    ]
    unmet = verify_finish_evidence(goal, actions_missing_filter)
    assert any("Category filter menu" in r for r in unmet)


# ---------------------------------------------------------------------------
# Invariant 2: Enter-to-Submit & Overwritten-Input Recovery
# ---------------------------------------------------------------------------


def test_system_prompt_contains_submit_true_guidance():
    assert "submit: true" in SYSTEM_PROMPT
    assert "Enter" in SYSTEM_PROMPT


def test_detect_overwritten_type_without_submit_emits_recovery_hint():
    snap_before = '- Page URL: https://app.test/\n- textbox "New entry" [ref=e1]: First item\n'
    snap_after = '- Page URL: https://app.test/\n- textbox "New entry" [ref=e1]: Second item\n'
    prev_actions = [
        {
            "action": {"action": "type", "text": "First item", "submit": False},
            "target": {"role": "textbox", "name": "New entry", "ref": "e1"},
            "before_url": "https://app.test/",
            "after_url": "https://app.test/",
        }
    ]
    hint = detect_overwritten_type_without_submit(
        prev_actions,
        current_target={"role": "textbox", "name": "New entry", "ref": "e1"},
        current_submit=False,
        before_snapshot=snap_before,
        after_snapshot=snap_after,
        before_url="https://app.test/",
        after_url="https://app.test/",
    )
    assert hint is not None
    assert "submit=True" in hint
    assert "press_key('Enter')" in hint

    # No hint when submit=True or when a new listitem appeared
    assert (
        detect_overwritten_type_without_submit(
            prev_actions,
            current_target={"role": "textbox", "name": "New entry", "ref": "e1"},
            current_submit=True,
            before_snapshot=snap_before,
            after_snapshot=snap_after,
            before_url="https://app.test/",
            after_url="https://app.test/",
        )
        is None
    )
    assert (
        detect_overwritten_type_without_submit(
            prev_actions,
            current_target={"role": "textbox", "name": "New entry", "ref": "e1"},
            current_submit=False,
            before_snapshot=snap_before,
            after_snapshot=snap_after + '- listitem "First item"\n',
            before_url="https://app.test/",
            after_url="https://app.test/",
        )
        is None
    )
