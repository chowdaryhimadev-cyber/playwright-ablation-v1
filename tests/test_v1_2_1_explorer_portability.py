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
