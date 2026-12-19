"""v1.2.1 TDD Suite: Explorer Portability (Phase 1 Closed-Loop Control + Phase 2 Interactivity Perception & Search)."""
from __future__ import annotations

import asyncio
import re
import subprocess


def test_v1_2_1_pure_alphanumeric_unique_username_passes_ast_rule8_and_tsc(tmp_path):
    """Test 1: unique_value USERNAME emits pure lowercase alphanumeric qauser<alnum> (^[a-z][a-z0-9]+$), passes AST Rule 8 & tsc."""
    from schemas.test_plan_ir import (
        ActionKind,
        ActionRole,
        ActionStepIR,
        AssertionIR,
        AssertionKind,
        LocatorChainIR,
        MatchMode,
        PomMethodIR,
        ProvenanceTag,
        RuntimeVarIR,
        SpecCallIR,
        TestPlanIR,
        UniqueValueShape,
        ValueSourceKind,
    )
    from utils.ir_compiler import emit_test_plan_to_files

    plan = TestPlanIR(
        module_name="reg_alnum",
        pom_class_name="RegAlnumPage",
        pom_instance_name="regAlnumPage",
        test_title="FR-V121-1: Register with pure alphanumeric unique username.",
        base_url_fallback="https://example.com/register",
        runtime_vars=[
            RuntimeVarIR(var_name="uniqueUsername", source="unique_value", unique_shape=UniqueValueShape.USERNAME, prefix="QA_"),
        ],
        locators=[
            LocatorChainIR(property_name="usernameBox", role="textbox", match_mode=MatchMode.EXACT, value="Username"),
            LocatorChainIR(property_name="registerBtn", role="button", match_mode=MatchMode.EXACT, value="Register"),
            LocatorChainIR(property_name="welcomeBanner", match_mode=MatchMode.TEXT_SUBSTRING, value="Welcome"),
        ],
        methods=[
            PomMethodIR(
                method_name="executeWorkflow",
                params=["uniqueUsername"],
                steps=[
                    ActionStepIR(
                        kind=ActionKind.FILL,
                        target_property="usernameBox",
                        input_param_name="uniqueUsername",
                        value_source=ValueSourceKind.UNIQUE_VALUE,
                        action_role=ActionRole.BUSINESS_MUTATION,
                    ),
                    ActionStepIR(
                        kind=ActionKind.CLICK,
                        target_property="registerBtn",
                        action_role=ActionRole.BUSINESS_MUTATION,
                    ),
                ],
            )
        ],
        spec_flow=[
            SpecCallIR(step_type="goto", url_path="https://example.com/register"),
            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow", pom_args=[""], pom_var_args=["uniqueUsername"]),
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id="O1",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description="Verify welcome banner",
                    kind=AssertionKind.TO_CONTAIN_TEXT,
                    target_property="welcomeBanner",
                    expected_var_name="uniqueUsername",
                ),
            ),
        ],
    )

    pom_p = tmp_path / "pages" / "regAlnumPage.ts"
    spec_p = tmp_path / "tests" / "regAlnum.spec.ts"
    emit_test_plan_to_files(plan, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")

    assert "qa_user_" not in spec_code
    assert "`qauser${runId}`" in spec_code

    # Evaluate the emitted runId + uniqueUsername expressions in Node to verify ^[a-z][a-z0-9]+$
    run_line = next(ln for ln in spec_code.splitlines() if "const runId =" in ln)
    user_line = next(ln for ln in spec_code.splitlines() if "const uniqueUsername =" in ln)
    node_res = subprocess.run(
        ["node", "-e", f"{run_line}\n{user_line}\nconsole.log(uniqueUsername);"],
        capture_output=True,
        text=True,
        check=True,
    )
    generated = node_res.stdout.strip()
    assert re.fullmatch(r"[a-z][a-z0-9]+", generated), f"Expected pure lowercase alphanumeric username, got {generated!r}"

    ast_res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ast_res.returncode == 0, f"AST validator failed: {ast_res.stdout}\n{ast_res.stderr}"


def test_v1_2_1_validation_error_submit_lock_blocks_repeat_until_field_edited(monkeypatch):
    """Test 2: Submit click producing validation error locks Submit until a form field is edited and injects error text."""
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    s_form = (
        "### Page\n- Page URL: https://example.com/register\n- Page Title: Register\n"
        "- main:\n  - textbox \"Username\" [ref=e1]\n  - button \"Register\" [ref=e2]\n"
    )
    s_err = s_form + "- alert [ref=e3]: Invalid username format\n"
    s_done = (
        "### Page\n- Page URL: https://example.com/success\n- Page Title: Registered\n"
        "- main:\n  - heading \"Welcome\" [ref=e4]\n"
    )

    class _RegMCP:
        def __init__(self) -> None:
            self.stage = "init"
            self.click_count = 0

        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_type":
                if str(args.get("text") or "") == "qauservalid":
                    self.stage = "fixed_input"
                else:
                    self.stage = "bad_input"
                return "Typed"
            if name == "browser_click":
                self.click_count += 1
                if self.stage == "fixed_input":
                    self.stage = "done"
                else:
                    self.stage = "err"
                return "Clicked"
            if name == "browser_snapshot":
                if self.stage == "err":
                    return s_err
                if self.stage == "done":
                    return s_done
                return s_form
            if name == "browser_evaluate":
                return "true"
            return ""

    mcp = _RegMCP()
    prompts_seen: list[str] = []
    decisions = iter([
        {"action": "click", "target_id": 1, "reason": "Submit first attempt", "goal_achieved": False},
        {"action": "click", "target_id": 1, "reason": "Try clicking Register again blindly", "goal_achieved": False},
        {"action": "type", "target_id": 0, "text": "qauservalid", "reason": "Fix username after reading error", "goal_achieved": False},
        {"action": "click", "target_id": 1, "reason": "Submit fixed form", "goal_achieved": False},
        {"action": "finish", "reason": "Registered successfully", "goal_achieved": True, "is_request_satisfied": True},
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts_seen.append(prompt)
        return next(decisions)

    result = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/register", decision_fn=_dec).run(
            "https://example.com/register",
            "Register a new user, submit the form, and verify registration succeeds.",
        )
    )
    assert result["status"] == "observed", f"Expected observed, got: {result.get('status')} | gap={result.get('gap')}"
    assert mcp.click_count == 2  # Turn 2 locked Register click was blocked without calling browser_click!
    assert any("VALIDATION_ERROR_SUBMIT_LOCKED" in p and "Invalid username format" in p for p in prompts_seen)


def test_v1_2_1_attempt1_inert_click_guard_blocks_reclick_on_unchanged_state(monkeypatch):
    """Test 3: Click producing zero state delta marks (fp, ref) inert immediately on Attempt 1 and blocks Turn 2 repeat."""
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    s_init = (
        "### Page\n- Page URL: https://example.com/shop\n- Page Title: Shop\n"
        "- navigation:\n  - link \"Menu page\" [ref=e1]\n"
        "- main:\n  - button \"Buy Item\" [ref=e2]\n"
    )
    s_done = (
        "### Page\n- Page URL: https://example.com/shop\n- Page Title: Shop\n"
        "- main:\n  - status [ref=e3]: Added to cart\n"
    )

    class _InertMCP:
        def __init__(self) -> None:
            self.clicked_refs: list[str] = []
            self.bought = False

        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_click":
                ref = str(args.get("target") or "")
                self.clicked_refs.append(ref)
                if ref == "e2":
                    self.bought = True
                return "Clicked"
            if name == "browser_snapshot":
                return s_done if self.bought else s_init
            if name == "browser_evaluate":
                return "true"
            return ""

    mcp = _InertMCP()
    prompts_seen: list[str] = []
    decisions = iter([
        {"action": "click", "target_id": 0, "reason": "Click Menu page", "goal_achieved": False},
        {"action": "click", "target_id": 0, "reason": "Try Menu page again", "goal_achieved": False},
        {"action": "click", "target_id": 1, "reason": "Click Buy Item instead", "goal_achieved": False},
        {"action": "finish", "reason": "Item added", "goal_achieved": True, "is_request_satisfied": True},
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts_seen.append(prompt)
        return next(decisions)

    result = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/shop", decision_fn=_dec).run(
            "https://example.com/shop",
            "Click Buy Item and verify Added to cart.",
        )
    )
    assert result["status"] == "observed", f"Expected observed, got: {result.get('status')} | gap={result.get('gap')}"
    assert mcp.clicked_refs == ["e1", "e2"]  # e1 was blocked on Turn 2!
    assert any("INERT_CLICK_BLOCKED_ON_SAME_STATE" in p for p in prompts_seen)


def test_v1_2_1_perception_retains_interactive_and_named_generic_drops_layout_wrappers():
    """Test 4: parse_controls retains named clickable generic ('Espresso') & cursor=pointer/tabindex generics while dropping layout wrappers."""
    from agents.explorer_v2.perception import LosslessPerception

    snap = (
        "### Page\n- Page URL: https://example.com/menu\n- Page Title: Menu\n"
        "- generic [ref=e1]:\n"
        "  - generic [ref=e2]:\n"
        "    - list [ref=e3]:\n"
        "      - listitem [ref=e4]:\n"
        "        - heading \"Espresso $10.00\" [level=4] [ref=e5]\n"
        "        - generic \"Espresso\" [ref=e6]: espresso\n"
        "      - listitem [ref=e7]:\n"
        "        - generic [cursor=pointer] [ref=e8]: Buy Now\n"
        "      - listitem [ref=e9]:\n"
        "        - generic [tabindex=0] [ref=e10]: Quick View\n"
    )
    ctrls = LosslessPerception(None, "https://example.com/menu").parse_controls(snap, "https://example.com/menu")
    names = {c["name"] for c in ctrls}
    refs = {c["ref"] for c in ctrls}
    assert "Espresso" in names
    assert "Buy Now" in names
    assert "Quick View" in names
    assert "e1" not in refs
    assert "e2" not in refs


def test_v1_2_1_search_snapshot_returns_hidden_refs_and_enforces_state_bound(monkeypatch):
    """Test 5: search_snapshot_raw finds hidden refs with parent context; runner persists promoted refs and enforces bound (max 2 per state)."""
    from agents.explorer_v2.perception import search_snapshot_raw
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    snap = (
        "### Page\n- Page URL: https://example.com/menu\n- Page Title: Menu\n"
        "- list [ref=e3]:\n"
        "  - listitem [ref=e4]:\n"
        "    - heading \"Espresso $10.00\" [level=4] [ref=e5]\n"
        "    - generic \"Espresso\" [ref=e6]: espresso\n"
    )
    matches = search_snapshot_raw(snap, "espresso")
    assert any(m["ref"] == "e6" and m["role"] == "generic" for m in matches)

    class _SearchMCP:
        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_snapshot":
                return snap
            if name == "browser_evaluate":
                return "true"
            return ""

    prompts_seen: list[str] = []
    decisions = iter([
        {"action": "search_snapshot", "search_query": "espresso", "reason": "Search 1"},
        {"action": "search_snapshot", "search_query": "espresso", "reason": "Search 2"},
        {"action": "search_snapshot", "search_query": "espresso", "reason": "Search 3 (exceeds bound)"},
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts_seen.append(prompt)
        return next(decisions)

    result = asyncio.run(
        FlowExplorerV2Runner(_SearchMCP(), "https://example.com/menu", decision_fn=_dec).run(
            "https://example.com/menu",
            "Find Espresso and click it.",
        )
    )
    assert result["status"] == "gap"
    assert any("e6" in p for p in prompts_seen[1:])


def test_v1_2_1_clickable_generic_get_by_label_and_get_by_text_compile_as_live_captured(tmp_path):
    """Test 6 (Mandatory Refinement 1): generic raw-CSS tries getByLabel first then getByText; both + getByTestId compile as live_captured."""
    from agents.explorer_v2.perception import LosslessPerception
    from utils.ir_compiler import build_locator_chain_ir

    class _LabelFirstMCP:
        def __init__(self, label_cnt: int, text_cnt: int) -> None:
            self.label_cnt = label_cnt
            self.text_cnt = text_cnt

        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_generate_locator":
                return "### Result\n`locator('.cup-body')`\n### Ran"
            if name == "browser_run_code_unsafe":
                code = str(args.get("code") or "")
                if 'getByLabel("Espresso", { exact: true })' in code:
                    return f"### Result\n{self.label_cnt}\n### Ran"
                if 'getByText("Espresso", { exact: true })' in code:
                    return f"### Result\n{self.text_cnt}\n### Ran"
                return "### Result\n0\n### Ran"
            return ""

    # Case A: getByLabel === 1 wins first
    tgt_label = {"ref": "e18", "role": "generic", "name": "Espresso"}
    asyncio.run(LosslessPerception(_LabelFirstMCP(1, 1), "https://example.com").capture_and_verify_locator(tgt_label))
    assert tgt_label["captured_locator_verified"] is True
    assert tgt_label["captured_locator"] == 'getByLabel("Espresso", { exact: true })'
    loc_label = build_locator_chain_ir("espressoTile", tgt_label, [])
    assert loc_label.locator_source == "live_captured"
    assert loc_label.match_mode.value == "label_exact"

    # Case B: getByLabel === 0 -> falls through to getByText === 1
    tgt_text = {"ref": "e18", "role": "generic", "name": "Espresso"}
    asyncio.run(LosslessPerception(_LabelFirstMCP(0, 1), "https://example.com").capture_and_verify_locator(tgt_text))
    assert tgt_text["captured_locator_verified"] is True
    assert tgt_text["captured_locator"] == 'getByText("Espresso", { exact: true })'
    loc_text = build_locator_chain_ir("espressoTile", tgt_text, [])
    assert loc_text.locator_source == "live_captured"
    assert loc_text.match_mode.value == "text_exact"

    # Case C: getByTestId directly from browser_generate_locator
    tgt_tid = {
        "role": "generic",
        "name": "Espresso",
        "captured_locator": 'getByTestId("espresso-tile")',
        "captured_locator_count": 1,
        "captured_locator_verified": True,
    }
    loc_tid = build_locator_chain_ir("espressoTile", tgt_tid, [])
    assert loc_tid.locator_source == "live_captured"
    assert loc_tid.match_mode.value == "test_id"


def test_v1_2_1_genuine_dead_end_page_still_fails_closed_as_gap(monkeypatch):
    """Test 7: Genuine dead-end page where inert click + search_snapshot yield no progress still fails closed as gap."""
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    snap = "### Page\n- Page URL: https://example.com/dead\n- main:\n  - button \"NoOp\" [ref=e1]\n"

    class _DeadMCP:
        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_snapshot":
                return snap
            if name == "browser_evaluate":
                return "true"
            return "Clicked"

    decisions = iter([
        {"action": "click", "target_id": 0, "reason": "Try NoOp"},
        {"action": "click", "target_id": 0, "reason": "Try NoOp again"},
        {"action": "click", "target_id": 0, "reason": "Try NoOp 3rd time"},
    ])

    async def _dec(_prompt: str, _schema: dict) -> dict:
        return next(decisions)

    result = asyncio.run(
        FlowExplorerV2Runner(_DeadMCP(), "https://example.com/dead", decision_fn=_dec).run(
            "https://example.com/dead",
            "Click Submit and verify confirmation.",
        )
    )
    assert result["status"] == "gap"


def test_v1_2_1_post_submit_skips_filled_input_delta_o1_and_emits_alert_confirmation():
    """Test 8: Filled input + submit navigation does NOT emit stale input toHaveValue O1; O1 binds to new post-submit alert."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    s_before = (
        "### Page\n- Page URL: https://example.com/register\n- Page Title: Register\n"
        "- main:\n"
        "  - textbox \"Username\" [ref=e1]\n"
        "  - button \"Register\" [ref=e2]\n"
    )
    s_typed = (
        "### Page\n- Page URL: https://example.com/register\n- Page Title: Register\n"
        "- main:\n"
        "  - textbox \"Username\" [ref=e1]: qauserabc123\n"
        "  - button \"Register\" [ref=e2]\n"
    )
    s_after = (
        "### Page\n- Page URL: https://example.com/login\n- Page Title: Login\n"
        "- main:\n"
        "  - alert:\n"
        "    - text: Successfully registered, you can log in now.\n"
        "  - textbox \"Username\" [ref=e3]\n"
        "  - button \"Login\" [ref=e4]\n"
    )

    trace = {
        "status": "observed",
        "entry_url": "https://example.com/register",
        "final_url": "https://example.com/login",
        "snapshots": {"initial": s_before, "final": s_after},
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "type", "text": "qauserabc123", "outcome_ids": ["O1"]},
                "target": {
                    "role": "textbox",
                    "name": "Username",
                    "ref": "e1",
                    "captured_locator": 'getByRole("textbox", { name: "Username" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/register",
                "before_snapshot": s_before,
                "after_snapshot": s_typed,
                "before_input_values": {"Username": ""},
                "after_input_values": {"Username": "qauserabc123"},
            },
            {
                "sequence": 1,
                "action": {"action": "click", "submit": True, "outcome_ids": ["O1"]},
                "target": {
                    "role": "button",
                    "name": "Register",
                    "ref": "e2",
                    "captured_locator": 'getByRole("button", { name: "Register" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/register",
                "after_url": "https://example.com/login",
                "before_snapshot": s_typed,
                "after_snapshot": s_after,
                "before_input_values": {"Username": "qauserabc123"},
                "after_input_values": {},
            },
        ],
    }

    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/register",
        class_name="RegisterPage",
        test_title="FR-V121-T8: Register and verify confirmation alert.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Register a new user, submit the form, and verify registration succeeds.", "assertion_required": True}],
        base_url="https://example.com/register",
    )
    assertions = [sc.assertion for sc in ir.spec_flow if sc.step_type == "assertion" and sc.assertion]
    assert not any(
        a.kind.value == "toHaveValue" and "username" in a.target_property.lower()
        for a in assertions
    ), f"Must not emit stale username toHaveValue after submit: {assertions}"
    assert any(
        a.provenance.value == "EXPLICIT_INTENT"
        and a.obligation_id == "O1"
        and "Successfully registered" in str(a.expected_value or "")
        for a in assertions
    ), f"Expected O1 EXPLICIT_INTENT assertion on confirmation alert, got: {assertions}"


def test_v1_2_1_non_submit_clicks_with_hidden_or_preexisting_validation_do_not_lock(monkeypatch):
    """Test 9: Non-submit clicks (Espresso, Proceed to checkout) with pre-existing/hidden validation_messages do NOT trigger VALIDATION_ERROR_SUBMIT_LOCKED."""
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    s_menu = (
        "### Page\n- Page URL: https://example.com/cart\n- Page Title: Cart\n"
        "- main:\n"
        "  - generic \"Espresso\" [ref=e1]: espresso\n"
        "  - button \"Proceed to checkout\" [ref=e2]\n"
    )
    s_added = (
        "### Page\n- Page URL: https://example.com/cart\n- Page Title: Cart\n"
        "- main:\n"
        "  - generic \"Espresso\" [ref=e1]: espresso\n"
        "  - button \"Proceed to checkout (1)\" [ref=e2]\n"
    )
    s_modal = (
        "### Page\n- Page URL: https://example.com/cart\n- Page Title: Cart\n"
        "- main:\n"
        "  - generic \"Espresso\" [ref=e1]: espresso\n"
        "  - button \"Proceed to checkout (1)\" [ref=e2]\n"
        "- dialog \"Payment details\" [ref=e3]:\n"
        "  - textbox \"Name\" [ref=e4]\n"
        "  - button \"Submit\" [ref=e5]\n"
    )
    s_filled = s_modal.replace('- textbox "Name" [ref=e4]', '- textbox "Name" [ref=e4]: Alice')
    s_paid = (
        "### Page\n- Page URL: https://example.com/cart\n- Page Title: Cart\n"
        "- main:\n"
        "  - status [ref=e6]: Thank you for your purchase.\n"
    )

    class _CartMCP:
        def __init__(self) -> None:
            self.stage = "menu"

        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_click":
                tgt = str(args.get("target") or "")
                if tgt == "e1":
                    self.stage = "added"
                elif tgt == "e2":
                    self.stage = "modal"
                elif tgt == "e5":
                    self.stage = "paid"
                return "Clicked"
            if name == "browser_type":
                self.stage = "filled"
                return "Typed"
            if name == "browser_snapshot":
                if self.stage == "added":
                    return s_added
                if self.stage == "modal":
                    return s_modal
                if self.stage == "filled":
                    return s_filled
                if self.stage == "paid":
                    return s_paid
                return s_menu
            if name == "browser_evaluate":
                fn = str(args.get("function") or "")
                if "validationMessage" in fn:
                    if self.stage in ("filled", "paid"):
                        return '### Result\n{"values": {"Name": "Alice"}, "invalid": {}, "loading": false}'
                    return '### Result\n{"values": {}, "invalid": {"Name": "Please fill out this field."}, "loading": false}'
                return "true"
            return ""

    prompts_seen: list[str] = []
    decisions = iter([
        {"action": "click", "target_id": 1, "reason": "Add Espresso", "goal_achieved": False},
        {"action": "click", "target_id": 0, "reason": "Open checkout modal", "goal_achieved": False},
        {"action": "type", "target_id": 1, "text": "Alice", "reason": "Fill Name", "goal_achieved": False},
        {"action": "click", "target_id": 2, "reason": "Submit order", "goal_achieved": False},
        {"action": "finish", "reason": "Purchase confirmed", "goal_achieved": True, "is_request_satisfied": True},
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts_seen.append(prompt)
        return next(decisions)

    result = asyncio.run(
        FlowExplorerV2Runner(_CartMCP(), "https://example.com/cart", decision_fn=_dec).run(
            "https://example.com/cart",
            "Add an Espresso, proceed to payment, fill Name, submit order, and verify thank you confirmation.",
        )
    )
    assert result["status"] == "observed", f"Expected observed, got {result.get('status')} | gap={result.get('gap')} | last_prompt={prompts_seen[-1][-400:] if prompts_seen else ''}"
    assert not any("VALIDATION_ERROR_SUBMIT_LOCKED" in p for p in prompts_seen)


def test_v1_2_1_new_visible_validation_after_submit_still_locks_and_unlocks(monkeypatch):
    """Test 10: Genuine NEW visible validation_messages after a submit click still triggers VALIDATION_ERROR_SUBMIT_LOCKED and unlocks on edit."""
    from agents.explorer_v2.runner import FlowExplorerV2Runner

    monkeypatch.delenv("TEST_USERNAME", raising=False)

    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    s_form = (
        "### Page\n- Page URL: https://example.com/register\n- Page Title: Register\n"
        "- main:\n  - textbox \"Username\" [ref=e1]\n  - button \"Register\" [ref=e2]\n"
    )
    s_done = (
        "### Page\n- Page URL: https://example.com/success\n- Page Title: Registered\n"
        "- main:\n  - heading \"Welcome\" [ref=e3]\n"
    )

    class _ValMCP:
        def __init__(self) -> None:
            self.stage = "init"
            self.clicks = 0

        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_type":
                self.stage = "fixed" if str(args.get("text") or "") == "qauserok" else "bad"
                return "Typed"
            if name == "browser_click":
                self.clicks += 1
                self.stage = "done" if self.stage == "fixed" else "err"
                return "Clicked"
            if name == "browser_snapshot":
                return s_done if self.stage == "done" else s_form
            if name == "browser_evaluate":
                fn = str(args.get("function") or "")
                if "validationMessage" in fn:
                    if self.stage == "err":
                        return '### Result\n{"values": {"Username": ""}, "invalid": {"Username": "Please fill out this field."}, "loading": false}'
                    if self.stage == "fixed":
                        return '### Result\n{"values": {"Username": "qauserok"}, "invalid": {}, "loading": false}'
                    return '### Result\n{"values": {"Username": ""}, "invalid": {}, "loading": false}'
                return "true"
            return ""

    mcp = _ValMCP()
    prompts_seen: list[str] = []
    decisions = iter([
        {"action": "click", "target_id": 1, "reason": "Submit empty form", "goal_achieved": False},
        {"action": "click", "target_id": 1, "reason": "Repeat locked submit", "goal_achieved": False},
        {"action": "type", "target_id": 0, "text": "qauserok", "reason": "Fill valid username", "goal_achieved": False},
        {"action": "click", "target_id": 1, "reason": "Submit fixed form", "goal_achieved": False},
        {"action": "finish", "reason": "Done", "goal_achieved": True, "is_request_satisfied": True},
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts_seen.append(prompt)
        return next(decisions)

    result = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/register", decision_fn=_dec).run(
            "https://example.com/register",
            "Register a new user, submit the form, and verify registration succeeds.",
        )
    )
    assert result["status"] == "observed", f"Expected observed, got {result.get('status')} | gap={result.get('gap')} | last_prompt={prompts_seen[-1][-400:] if prompts_seen else ''}"
    assert mcp.clicks == 2
    assert any("VALIDATION_ERROR_SUBMIT_LOCKED" in p for p in prompts_seen)


def test_v1_2_1_modal_close_excludes_baseline_nav_links_from_o1():
    """Test 11: Modal-close reappearance of baseline nav link (Menu page) is excluded from O1; O1 binds to new confirmation text."""
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    s_initial = (
        "### Page\n- Page URL: https://example.com/\n- Page Title: Coffee\n"
        "- navigation:\n"
        "  - link \"Menu page\" [ref=e1]\n"
        "- main:\n"
        "  - button \"Checkout\" [ref=e2]\n"
    )
    s_modal = (
        "### Page\n- Page URL: https://example.com/\n- Page Title: Coffee\n"
        "- dialog \"Payment details\" [ref=e3]:\n"
        "  - textbox \"Name\" [ref=e4]\n"
        "  - button \"Submit\" [ref=e5]\n"
    )
    s_filled = s_modal.replace('- textbox "Name" [ref=e4]', '- textbox "Name" [ref=e4]: Alice')
    s_final = (
        "### Page\n- Page URL: https://example.com/\n- Page Title: Coffee\n"
        "- navigation:\n"
        "  - link \"Menu page\" [ref=e1]\n"
        "- main:\n"
        "  - status [ref=e6]: Thanks for your purchase.\n"
    )

    trace = {
        "status": "observed",
        "entry_url": "https://example.com/",
        "final_url": "https://example.com/",
        "snapshots": {"initial": s_initial, "final": s_final},
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click", "outcome_ids": ["O1"]},
                "target": {
                    "role": "button",
                    "name": "Checkout",
                    "ref": "e2",
                    "captured_locator": 'getByRole("button", { name: "Checkout" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/",
                "after_url": "https://example.com/",
                "before_snapshot": s_initial,
                "after_snapshot": s_modal,
            },
            {
                "sequence": 1,
                "action": {"action": "type", "text": "Alice", "outcome_ids": ["O1"]},
                "target": {
                    "role": "textbox",
                    "name": "Name",
                    "ref": "e4",
                    "captured_locator": 'getByRole("textbox", { name: "Name" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/",
                "after_url": "https://example.com/",
                "before_snapshot": s_modal,
                "after_snapshot": s_filled,
            },
            {
                "sequence": 2,
                "action": {"action": "click", "submit": True, "outcome_ids": ["O1"]},
                "target": {
                    "role": "button",
                    "name": "Submit",
                    "ref": "e5",
                    "captured_locator": 'getByRole("button", { name: "Submit" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/",
                "after_url": "https://example.com/",
                "before_snapshot": s_filled,
                "after_snapshot": s_final,
            },
        ],
    }

    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/",
        class_name="CoffeePage",
        test_title="FR-V121-T11: Modal close excludes baseline Menu page link from O1.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Submit payment and verify purchase confirmation.", "assertion_required": True}],
        base_url="https://example.com/",
    )
    assertions = [sc.assertion for sc in ir.spec_flow if sc.step_type == "assertion" and sc.assertion]
    assert not any(
        "menu page" in str(a.expected_value or "").lower() or "menupage" in a.target_property.lower()
        for a in assertions
    ), f"Must not bind O1 to baseline nav link Menu page: {assertions}"
    assert any(
        a.provenance.value == "EXPLICIT_INTENT"
        and a.obligation_id == "O1"
        and "thanks for your purchase" in str(a.expected_value or "").lower()
        for a in assertions
    ), f"Expected O1 EXPLICIT_INTENT assertion on 'Thanks for your purchase.', got: {assertions}"


def test_v1_2_1_perception_drains_transient_toast_events():
    """Test 12: perception.py drains window.__qaTransientEvents into state.transient_events and handles empty/error safely."""
    from agents.explorer_v2.perception import LosslessPerception

    snap = "### Page\n- Page URL: https://example.com/\n- main:\n  - button \"Pay\" [ref=e1]\n"

    class _ToastMCP:
        def __init__(self, mode: str) -> None:
            self.mode = mode

        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_snapshot":
                return snap
            if name == "browser_evaluate":
                fn = str(args.get("function") or "")
                if "__qaToastObserverInstalled" in fn:
                    if self.mode == "error":
                        raise RuntimeError("eval failed")
                    if self.mode == "empty":
                        return '### Result\n{"values": {}, "invalid": {}, "loading": false, "transient_events": []}'
                    return (
                        '### Result\n{"values": {}, "invalid": {}, "loading": false, '
                        '"transient_events": [{"role": "status", "text": "Thanks for your purchase."}]}'
                    )
                return '{"url": "https://example.com/", "text": "Pay"}'
            return ""

    perc_ok = LosslessPerception(_ToastMCP("toast"), "https://example.com/")
    st_ok = asyncio.run(perc_ok.observe("https://example.com/", include_rendered=True))
    assert st_ok.transient_events == [{"role": "status", "text": "Thanks for your purchase."}]
    assert "__QA_TRANSIENT_EVENTS__" in st_ok.rendered_text

    perc_empty = LosslessPerception(_ToastMCP("empty"), "https://example.com/")
    st_empty = asyncio.run(perc_empty.observe("https://example.com/", include_rendered=True))
    assert st_empty.transient_events == []

    perc_err = LosslessPerception(_ToastMCP("error"), "https://example.com/")
    st_err = asyncio.run(perc_err.observe("https://example.com/", include_rendered=True))
    assert st_err.transient_events == []


def test_v1_2_1_compiler_promotes_transient_toast_to_o1_assertion(tmp_path):
    """Test 13: Modal-close trace with transient_events toast promotes toast to O1 EXPLICIT_INTENT assertion and passes AST validator."""
    import subprocess
    from utils.ir_compiler import compile_trace_to_test_plan_ir

    s_initial = (
        "### Page\n- Page URL: https://example.com/\n- Page Title: Coffee\n"
        "- navigation:\n"
        "  - link \"Menu page\" [ref=e1]\n"
        "- main:\n"
        "  - button \"Checkout\" [ref=e2]\n"
    )
    s_modal = (
        "### Page\n- Page URL: https://example.com/\n- Page Title: Coffee\n"
        "- dialog \"Payment details\" [ref=e3]:\n"
        "  - textbox \"Name\" [ref=e4]\n"
        "  - button \"Submit\" [ref=e5]\n"
    )
    s_filled = s_modal.replace('- textbox "Name" [ref=e4]', '- textbox "Name" [ref=e4]: Alice')
    s_final = (
        "### Page\n- Page URL: https://example.com/\n- Page Title: Coffee\n"
        "- navigation:\n"
        "  - link \"Menu page\" [ref=e1]\n"
        "- main:\n"
        "  - button \"Checkout\" [ref=e2]\n"
    )

    toast_msg = "Thanks for your purchase. Please check your email for coffee."
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/",
        "final_url": "https://example.com/",
        "snapshots": {"initial": s_initial, "final": s_final},
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "click", "outcome_ids": ["O1"]},
                "target": {
                    "role": "button",
                    "name": "Checkout",
                    "ref": "e2",
                    "captured_locator": 'getByRole("button", { name: "Checkout" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/",
                "after_url": "https://example.com/",
                "before_snapshot": s_initial,
                "after_snapshot": s_modal,
            },
            {
                "sequence": 1,
                "action": {"action": "type", "text": "Alice", "outcome_ids": ["O1"]},
                "target": {
                    "role": "textbox",
                    "name": "Name",
                    "ref": "e4",
                    "captured_locator": 'getByRole("textbox", { name: "Name" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/",
                "after_url": "https://example.com/",
                "before_snapshot": s_modal,
                "after_snapshot": s_filled,
            },
            {
                "sequence": 2,
                "action": {"action": "click", "submit": True, "outcome_ids": ["O1"]},
                "target": {
                    "role": "button",
                    "name": "Submit",
                    "ref": "e5",
                    "captured_locator": 'getByRole("button", { name: "Submit" })',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://example.com/",
                "after_url": "https://example.com/",
                "before_snapshot": s_filled,
                "after_snapshot": s_final,
                "transient_events": [{"role": "status", "text": toast_msg}],
            },
        ],
    }

    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/",
        class_name="CoffeeToastPage",
        test_title="FR-V121-T13: Transient toast promoted to O1 assertion.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Submit payment and verify purchase confirmation.", "assertion_required": True}],
        base_url="https://example.com/",
    )
    assertions = [sc.assertion for sc in ir.spec_flow if sc.step_type == "assertion" and sc.assertion]
    assert any(
        a.provenance.value == "EXPLICIT_INTENT"
        and a.obligation_id == "O1"
        and toast_msg in str(a.expected_value or "")
        for a in assertions
    ), f"Expected O1 EXPLICIT_INTENT assertion on transient toast, got: {assertions}"

    # Emit via ts_emitter.js and verify AST validator accepts the generated POM + spec
    ir_path = tmp_path / "ir.json"
    out_pages = tmp_path / "pages"
    out_tests = tmp_path / "tests"
    out_pages.mkdir()
    out_tests.mkdir()
    pom_file = out_pages / "CoffeeToastPage.ts"
    spec_file = out_tests / "coffee.spec.ts"
    ir_path.write_text(ir.model_dump_json(indent=2), encoding="utf-8")
    subprocess.run(
        ["node", "validators/ts_emitter.js", str(ir_path), str(pom_file), str(spec_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    ast_res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_file), str(spec_file)],
        capture_output=True,
        text=True,
    )
    assert ast_res.returncode == 0, f"AST validator failed: {ast_res.stdout}\n{ast_res.stderr}"



