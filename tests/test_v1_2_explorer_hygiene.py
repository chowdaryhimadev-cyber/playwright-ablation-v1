"""v1.2 Step 4 TDD Suite: Explorer Completion Hygiene (Same-URL Postback & Post-Dialog Finish)."""
from __future__ import annotations

import asyncio

from agents.explorer_v2.ledger import MilestoneTracker, compute_state_fingerprint
from agents.explorer_v2.runner import FlowExplorerV2Runner


def test_v1_2_same_url_postback_title_and_form_change_satisfies_submit_milestone():
    """Test 1: Same-URL postback with Page Title change & form textbox removal satisfies submit milestone."""
    wf = "Fill out the registration form with synthetic user details, submit the registration, and verify the welcome message."
    tracker = MilestoneTracker.from_workflow(wf)
    assert any(m.kind == "submit" for m in tracker.milestones)

    before_snap = (
        "### Page\n- Page URL: https://example.com/register\n- Page Title: Demo | Register\n"
        "- textbox \"Username\" [ref=e1]\n- textbox \"Password\" [ref=e2]\n- button \"Register\" [ref=e3]\n"
    )
    after_snap = (
        "### Page\n- Page URL: https://example.com/register\n- Page Title: Demo | Customer Created\n"
        "- heading \"Welcome qa_user\" [ref=e4]\n- paragraph [ref=e5]: Your account was created successfully.\n"
    )
    before_ctrls = [
        {"role": "textbox", "name": "Username"},
        {"role": "textbox", "name": "Password"},
        {"role": "button", "name": "Register"},
    ]
    after_ctrls = []
    before_fp = compute_state_fingerprint("https://example.com/register", before_snap, before_ctrls)
    after_fp = compute_state_fingerprint("https://example.com/register", after_snap, after_ctrls)

    # First satisfy M1 (input), then click Register on same URL
    tracker.milestones[0].status = "satisfied"
    tracker.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Register"},
        before_url="https://example.com/register",
        after_url="https://example.com/register",
        before_snapshot=before_snap,
        after_snapshot=after_snap,
        before_controls=before_ctrls,
        after_controls=after_ctrls,
        before_fp=before_fp,
        after_fp=after_fp,
        after_validation_messages={},
    )
    assert tracker.pending_milestones() == []


def test_v1_2_same_url_failed_submit_with_validation_error_or_unchanged_form_stays_pending():
    """Test 2: Same-URL failed submit (validation error OR unchanged form) keeps submit milestone pending (fail closed)."""
    wf = "Fill out the registration form, submit the registration, and verify account created."

    before_snap = (
        "### Page\n- Page URL: https://example.com/register\n- Page Title: Demo | Register\n"
        "- textbox \"Username\" [ref=e1]\n- button \"Register\" [ref=e2]\n"
    )
    err_snap = before_snap + "- generic [ref=e3]: This username already exists.\n"
    ctrls = [{"role": "textbox", "name": "Username"}, {"role": "button", "name": "Register"}]
    before_fp = compute_state_fingerprint("https://example.com/register", before_snap, ctrls)
    err_fp = compute_state_fingerprint("https://example.com/register", err_snap, ctrls)

    # Sub-case A: validation error appeared even though fingerprint changed
    t_a = MilestoneTracker.from_workflow(wf)
    t_a.milestones[0].status = "satisfied"
    t_a.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Register"},
        before_url="https://example.com/register",
        after_url="https://example.com/register",
        before_snapshot=before_snap,
        after_snapshot=err_snap,
        before_controls=ctrls,
        after_controls=ctrls,
        before_fp=before_fp,
        after_fp=err_fp,
        after_validation_messages={"inline_0": "This username already exists."},
    )
    assert len(t_a.pending_milestones()) == 1

    # Sub-case B: unchanged form (fp_changed=False)
    t_b = MilestoneTracker.from_workflow(wf)
    t_b.milestones[0].status = "satisfied"
    t_b.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Register"},
        before_url="https://example.com/register",
        after_url="https://example.com/register",
        before_snapshot=before_snap,
        after_snapshot=before_snap,
        before_controls=ctrls,
        after_controls=ctrls,
        before_fp=before_fp,
        after_fp=before_fp,
        after_validation_messages={},
    )
    assert len(t_b.pending_milestones()) == 1


def test_v1_2_auto_handled_dialog_prevents_duplicate_handle_dialog_and_allows_finish_on_unchanged_dom(monkeypatch):
    """Test 3: Auto-handled dialog satisfies dialog milestones, steers redundant handle_dialog without extra MCP call, and allows finish on unchanged DOM."""
    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    snap = (
        "### Page\n- Page URL: https://example.com/alerts\n- Page Title: Alerts\n"
        "- main:\n  - button \"Confirm\" [ref=e1]\n"
    )
    dialog_snap = (
        "### Modal state\n- [confirm dialog with message \"Proceed?\"] can be handled by browser_handle_dialog\n"
        + snap
    )

    class _DialogMCP:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []
            self.dialog_open = False

        async def call_tool(self, name: str, args: dict) -> str:
            self.calls.append((name, dict(args)))
            if name == "browser_click":
                self.dialog_open = True
                return "### Modal state\n- [confirm dialog with message \"Proceed?\"] can be handled by browser_handle_dialog"
            if name == "browser_handle_dialog":
                self.dialog_open = False
                return "Dialog accepted"
            if name == "browser_snapshot":
                if self.dialog_open:
                    raise RuntimeError('### Modal state\n- ["confirm" dialog with message "Proceed?"] can be handled by browser_handle_dialog')
                return snap
            if name == "browser_evaluate":
                return "true"
            return ""

    mcp = _DialogMCP()
    prompts_seen: list[str] = []
    decisions = iter([
        {"action": "click", "target_id": 0, "reason": "Trigger confirm dialog", "goal_achieved": False},
        {"action": "handle_dialog", "dialog_accept": True, "reason": "Redundant dialog accept", "goal_achieved": False},
        {"action": "finish", "reason": "Dialog handled; DOM unchanged", "goal_achieved": False, "is_request_satisfied": True},
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts_seen.append(prompt)
        return next(decisions)

    result = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/alerts", decision_fn=_dec).run(
            "https://example.com/alerts",
            "Trigger the confirmation dialog, accept the confirmation dialog, and verify the resulting state.",
        )
    )
    assert result["status"] == "observed", f"Expected observed, got: {result.get('status')} | gap={result.get('gap')}"
    handle_calls = [args for name, args in mcp.calls if name == "browser_handle_dialog"]
    assert len(handle_calls) == 1  # Only Turn 1 auto-handle; Turn 2 redundant handle_dialog was steered without MCP call
    assert any("DIALOG_ALREADY_HANDLED" in p for p in prompts_seen)


def test_v1_2_genuine_premature_finish_with_zero_progress_still_fails_closed_as_gap(monkeypatch):
    """Test 4: Premature finish with zero actions on a dialog workflow still fails closed as gap with unmet M1."""
    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    snap = (
        "### Page\n- Page URL: https://example.com/alerts\n- Page Title: Alerts\n"
        "- main:\n  - button \"Confirm\" [ref=e1]\n"
    )

    class _IdleMCP:
        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_snapshot":
                return snap
            if name == "browser_evaluate":
                return "true"
            return ""

    async def _always_finish(_prompt: str, _schema: dict) -> dict:
        return {"action": "finish", "reason": "Done immediately", "goal_achieved": True, "is_request_satisfied": True}

    result = asyncio.run(
        FlowExplorerV2Runner(_IdleMCP(), "https://example.com/alerts", decision_fn=_always_finish).run(
            "https://example.com/alerts",
            "Trigger the confirmation dialog, accept the confirmation dialog, and verify the resulting state.",
        )
    )
    assert result["status"] == "gap"
    assert "M1" in str(result.get("gap") or "")


def test_v1_2_preexisting_welcome_header_and_failed_submit_button_keeps_milestone_pending():
    """Test 5 (Mandatory Fix 1): Pre-existing 'Welcome' header + failed 'Submit' with validation error MUST keep submit milestone pending."""
    wf = "Fill out the form, submit the form, and verify confirmation."
    tracker = MilestoneTracker.from_workflow(wf)
    tracker.milestones[0].status = "satisfied"

    before_snap = (
        "### Page\n- Page URL: https://example.com/form\n- Page Title: Welcome Portal\n"
        "- banner:\n  - heading \"Welcome\" [ref=e0]\n"
        "- textbox \"Email\" [ref=e1]\n- button \"Submit\" [ref=e2]\n"
    )
    after_snap_err = before_snap + "- alert [ref=e3]: Invalid email\n"
    ctrls = [{"role": "textbox", "name": "Email"}, {"role": "button", "name": "Submit"}]
    before_fp = compute_state_fingerprint("https://example.com/form", before_snap, ctrls)
    after_fp_err = compute_state_fingerprint("https://example.com/form", after_snap_err, ctrls)

    # Even though button name 'Submit' matches token_hit AND 'Welcome' is in after_snap, validation error MUST fail closed!
    tracker.evaluate_post_action(
        action="click",
        target={"role": "button", "name": "Submit"},
        before_url="https://example.com/form",
        after_url="https://example.com/form",
        before_snapshot=before_snap,
        after_snapshot=after_snap_err,
        before_controls=ctrls,
        after_controls=ctrls,
        before_fp=before_fp,
        after_fp=after_fp_err,
        after_validation_messages={"email": "Invalid email"},
    )
    assert len(tracker.pending_milestones()) == 1
