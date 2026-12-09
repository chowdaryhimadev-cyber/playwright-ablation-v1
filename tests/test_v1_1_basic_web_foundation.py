"""Unit tests for v1.1 Basic-Website Foundation upgrades (Dialog, Wait, Form Batching, Input Delta & AST Strict Typing)."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from agents.explorer_v2.runner import FlowExplorerV2Runner
from agents.explorer_v2.tool_guards import ToolGuards
from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files
from utils.trace_synthesis import compact_workflow_trace


class _DialogFakeMCP:
    def __init__(self, initial_snap: str, after_snap: str, dialog_msg: str) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._initial = initial_snap
        self._after = after_snap
        self._dialog_msg = dialog_msg
        self._clicked = False
        self._dialog_open = False

    async def call_tool(self, name: str, args: dict) -> str:
        self.calls.append((name, dict(args)))
        if name == "browser_click":
            self._clicked = True
            self._dialog_open = True
            return "clicked"
        if name == "browser_handle_dialog":
            self._dialog_open = False
            return "handled"
        if name == "browser_snapshot":
            if self._dialog_open:
                raise RuntimeError(
                    'Tool browser_snapshot returned error: ### Error\n'
                    'Error: Tool "browser_snapshot" does not handle the modal state.\n'
                    '### Modal state\n'
                    f'- ["alert" dialog with message "{self._dialog_msg}"]: can be handled by browser_handle_dialog'
                )
            return self._after if self._clicked else self._initial
        if name == "browser_evaluate":
            return "true"
        return ""


def test_upgrade1_native_dialog_handled_and_compiled_hoisted_without_any(tmp_path, monkeypatch):
    """Upgrade 1: Native alert dialog is handled via browser_handle_dialog, satisfies milestone, and emits typed hoisted page.once."""
    async def _fast_sleep(_s: float) -> None:
        return None
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    s0 = (
        "Page URL: https://example.com/bank\n"
        "- main:\n"
        "  - button \"Add Customer\" [ref=e1]\n"
    )
    s1 = (
        "Page URL: https://example.com/bank\n"
        "- main:\n"
        "  - button \"Add Customer\" [ref=e1]\n"
        "  - status \"Customer added\" [ref=e2]\n"
    )
    mcp = _DialogFakeMCP(s0, s1, "Customer added successfully with customer id :6")
    decs = iter([
        {"action": "click", "target_id": 0, "reason": "Submit customer form"},
        {"action": "finish", "goal_achieved": True, "is_request_satisfied": True, "success": True, "reason": "Customer created and alert accepted"},
    ])

    async def _dec(_prompt: str, _schema: dict) -> dict:
        return next(decs)

    obs = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/bank", decision_fn=_dec).run(
            "https://example.com/bank",
            "Click Add Customer, accept the alert dialog, and verify customer created.",
        )
    )
    assert obs["status"] == "observed"
    dlg_calls = [args for name, args in mcp.calls if name == "browser_handle_dialog"]
    assert dlg_calls == [{"accept": True}]
    assert any(a["action"]["action"] == "handle_dialog" for a in obs["actions"])

    compact = compact_workflow_trace(obs)
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/bank",
        class_name="BankPage",
        test_title="FR-DIALOG: Add customer and accept alert.",
        compact_trace=compact,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Add customer and verify status.", "assertion_required": True}],
        base_url="https://example.com/bank",
    )
    pom_path = tmp_path / "pages" / "bankPage.ts"
    spec_path = tmp_path / "tests" / "bank.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    pom_code = pom_path.read_text(encoding="utf-8")
    assert "this.page.once('dialog', async (dialog: Dialog) => { this.dialogMessages.push(dialog.message()); await dialog.accept(); });" in pom_code
    assert ": any" not in pom_code
    assert pom_code.index("this.page.once('dialog'") < pom_code.index(".click()")


def test_upgrade2_condition_based_wait_allows_20s_ceiling_and_emits_timeout(tmp_path):
    """Upgrade 2: Condition-based wait_text allows up to 20s ceiling in ToolGuards and emits { timeout: 20000 } on async causal delta."""
    guards = ToolGuards("https://example.com/ajax")
    d1 = guards.before_tool_call("wait", {"role": "document", "name": "https://example.com/ajax"}, "https://example.com/ajax", key_name="Data loaded", state_fingerprint="fp1")
    d2 = guards.before_tool_call("wait", {"role": "document", "name": "https://example.com/ajax"}, "https://example.com/ajax", key_name="Data loaded", state_fingerprint="fp1")
    assert d1.allowed and d2.allowed

    s0 = (
        "- main:\n"
        "  - heading \"AJAX Data\" [ref=e1]\n"
        "  - button \"Button Triggering AJAX Request\" [ref=e2]\n"
    )
    s1 = (
        "- main:\n"
        "  - heading \"AJAX Data\" [ref=e1]\n"
        "  - button \"Button Triggering AJAX Request\" [ref=e2]\n"
        "  - paragraph [ref=e3]: Data loaded with AJAX get request.\n"
    )
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/ajax",
        "final_url": "https://example.com/ajax",
        "snapshots": {"initial": s0, "final": s1},
        "initial_snapshot": s0,
        "final_snapshot": s1,
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Button Triggering AJAX Request"},
                "before_url": "https://example.com/ajax",
                "after_url": "https://example.com/ajax",
                "before_snapshot": s0,
                "after_snapshot": s1,
                "semantic_delta": {
                    "added": [{"role": "paragraph", "name": "Data loaded with AJAX get request."}],
                    "removed": [],
                },
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/ajax",
        class_name="AjaxPage",
        test_title="FR-AJAX: Click button, wait for async AJAX response, verify loaded label appears.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Wait for async AJAX response and verify loaded label appears.", "assertion_required": True}],
        base_url="https://example.com/ajax",
    )
    pom_path = tmp_path / "pages" / "ajaxPage.ts"
    spec_path = tmp_path / "tests" / "ajax.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert "Data loaded with AJAX get request." in spec_code
    assert "{ timeout: 20000 }" in spec_code


class _FillFormFakeMCP:
    def __init__(self, s0: str, s1: str) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._s0 = s0
        self._s1 = s1
        self._filled = False

    async def call_tool(self, name: str, args: dict) -> str:
        self.calls.append((name, dict(args)))
        if name == "browser_fill_form":
            self._filled = True
            return "filled"
        if name == "browser_snapshot":
            return self._s1 if self._filled else self._s0
        if name == "browser_evaluate":
            return "true"
        return ""


def test_upgrade3_fill_form_batches_fields_and_expands_per_field_trace(monkeypatch):
    """Upgrade 3: fill_form executes 1 MCP batch call and expands into individual per-field observations compatible with compact_workflow_trace."""
    async def _fast_sleep(_s: float) -> None:
        return None
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    s0 = (
        "Page URL: https://example.com/register\n"
        "- main:\n"
        "  - textbox \"First Name\" [ref=e1]\n"
        "  - textbox [ref=e2]\n"
    )
    s1 = (
        "Page URL: https://example.com/register\n"
        "- main:\n"
        "  - textbox \"First Name\" [ref=e1]: Alex\n"
        "  - textbox [ref=e2]: Mercer\n"
    )
    mcp = _FillFormFakeMCP(s0, s1)
    decs = iter([
        {
            "action": "fill_form",
            "fields": [{"target_id": 0, "value": "Alex"}, {"target_id": 1, "value": "Mercer"}],
            "reason": "Fill registration fields in one batch",
        },
        {"action": "finish", "goal_achieved": True, "is_request_satisfied": True, "success": True, "reason": "Form filled"},
    ])

    async def _dec(_prompt: str, _schema: dict) -> dict:
        return next(decs)

    obs = asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/register", decision_fn=_dec).run(
            "https://example.com/register",
            "Fill First Name and Last Name.",
        )
    )
    assert obs["status"] == "observed"
    ff_calls = [args for name, args in mcp.calls if name == "browser_fill_form"]
    assert len(ff_calls) == 1
    assert [f["target"] for f in ff_calls[0]["fields"]] == ["e1", "e2"]
    assert len(obs["actions"]) == 2
    # Compact trace must succeed even for unnamed textbox (ref=e2)
    compact = compact_workflow_trace(obs)
    assert len(compact["actions"]) == 2


def test_upgrade4_input_value_delta_regex_static_heading_ban_and_frames_ast_rule9(tmp_path):
    """Upgrade 4: GUID input value delta emits toHaveValue(/.+/); static unchanged heading is banned; frame POM passes AST Rule 9."""
    # 1. Shadow DOM GUID input value transition -> toHaveValue(/.+/)
    s0 = (
        "- main:\n"
        "  - heading \"Shadow DOM\" [ref=e1]\n"
        "  - textbox [ref=e2]\n"
        "  - button \"Generate\" [ref=e3]\n"
    )
    trace_guid = {
        "status": "observed",
        "entry_url": "https://example.com/shadowdom",
        "final_url": "https://example.com/shadowdom",
        "initial_snapshot": s0,
        "final_snapshot": s0,
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Generate"},
                "before_url": "https://example.com/shadowdom",
                "after_url": "https://example.com/shadowdom",
                "before_snapshot": s0,
                "after_snapshot": s0,
                "before_input_values": {"editField": ""},
                "after_input_values": {"editField": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"},
            }
        ],
    }
    ir_guid = compile_trace_to_test_plan_ir(
        module_name="https://example.com/shadowdom",
        class_name="ShadowPage",
        test_title="FR-SHADOW: Generate GUID and verify value appears.",
        compact_trace=trace_guid,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify generated GUID appears in input field.", "assertion_required": True}],
        base_url="https://example.com/shadowdom",
    )
    pom_p = tmp_path / "pages" / "shadowPage.ts"
    spec_p = tmp_path / "tests" / "shadow.spec.ts"
    emit_test_plan_to_files(ir_guid, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    assert "toHaveValue(/.+/)" in spec_code
    assert 'toHaveText("Shadow DOM")' not in spec_code

    # 2. Static unchanged heading on same-URL no-delta action must NOT become a WORKFLOW_OUTCOME heading assertion
    trace_static = {
        "status": "observed",
        "entry_url": "https://example.com/dynamicid",
        "final_url": "https://example.com/dynamicid",
        "initial_snapshot": "- main:\n  - heading \"Dynamic ID\" [ref=e1]\n  - button \"Button with Dynamic ID\" [ref=e2]\n",
        "final_snapshot": "- main:\n  - heading \"Dynamic ID\" [ref=e1]\n  - button \"Button with Dynamic ID\" [ref=e2]\n",
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Button with Dynamic ID"},
                "before_url": "https://example.com/dynamicid",
                "after_url": "https://example.com/dynamicid",
                "before_snapshot": "- main:\n  - heading \"Dynamic ID\" [ref=e1]\n  - button \"Button with Dynamic ID\" [ref=e2]\n",
                "after_snapshot": "- main:\n  - heading \"Dynamic ID\" [ref=e1]\n  - button \"Button with Dynamic ID\" [ref=e2]\n",
            }
        ],
    }
    ir_static = compile_trace_to_test_plan_ir(
        module_name="https://example.com/dynamicid",
        class_name="DynamicPage",
        test_title="FR-DYN: Click button with dynamic ID.",
        compact_trace=trace_static,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Click button and verify interaction.", "assertion_required": True}],
        base_url="https://example.com/dynamicid",
    )
    pom_d = tmp_path / "pages" / "dynamicPage.ts"
    spec_d = tmp_path / "tests" / "dynamic.spec.ts"
    emit_test_plan_to_files(ir_static, str(pom_d), str(spec_d))
    assert 'toHaveText("Dynamic ID")' not in spec_d.read_text(encoding="utf-8")

    # 3. Frame POM passes AST Rule 9 with zero explicit ': any'
    trace_frame = {
        "status": "observed",
        "entry_url": "https://example.com/frames",
        "final_url": "https://example.com/frames",
        "initial_snapshot": "- main:\n  - button \"Inner Button\" [ref=e1]\n",
        "final_snapshot": "- main:\n  - button \"Inner Button\" [ref=e1]\n  - paragraph \"Frame Clicked\" [ref=e2]\n",
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {
                    "role": "button",
                    "name": "Inner Button",
                    "frames": ["iframe#frame-outer", "iframe#frame-inner"],
                },
                "before_url": "https://example.com/frames",
                "after_url": "https://example.com/frames",
                "before_snapshot": "- main:\n  - button \"Inner Button\" [ref=e1]\n",
                "after_snapshot": "- main:\n  - button \"Inner Button\" [ref=e1]\n  - paragraph \"Frame Clicked\" [ref=e2]\n",
            }
        ],
    }
    ir_frame = compile_trace_to_test_plan_ir(
        module_name="https://example.com/frames",
        class_name="FramesPage",
        test_title="FR-FRAMES: Click inside nested frame and verify text.",
        compact_trace=trace_frame,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Frame Clicked appears.", "assertion_required": True}],
        base_url="https://example.com/frames",
    )
    pom_f = tmp_path / "pages" / "framesPage.ts"
    spec_f = tmp_path / "tests" / "frames.spec.ts"
    emit_test_plan_to_files(ir_frame, str(pom_f), str(spec_f))
    pom_f_code = pom_f.read_text(encoding="utf-8")
    assert ": any" not in pom_f_code
    assert "(el: Element)" in pom_f_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_f), str(spec_f)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"




def test_v1_1_1_fix1_conditional_main_landmark_scoping(tmp_path):
    """Fix 1: Pages without a <main> landmark omit getByRole('main') on input-value delta locators and pass AST Rule 13."""
    s0 = (
        "- generic:\n"
        "  - heading \"Widget\" [ref=e1]\n"
        "  - textbox [ref=e2]\n"
        "  - button \"Generate\" [ref=e3]\n"
    )
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/widget",
        "final_url": "https://example.com/widget",
        "snapshots": {"initial": s0, "final": s0},
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Generate"},
                "before_url": "https://example.com/widget",
                "after_url": "https://example.com/widget",
                "before_snapshot": s0,
                "after_snapshot": s0,
                "before_input_values": {"tokenField": ""},
                "after_input_values": {"tokenField": "123e4567-e89b-12d3-a456-426614174000"},
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/widget",
        class_name="WidgetPage",
        test_title="FR-FIX1: Generate token without main landmark.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify generated token appears.", "assertion_required": True}],
        base_url="https://example.com/widget",
    )
    pom_p = tmp_path / "pages" / "widgetPage.ts"
    spec_p = tmp_path / "tests" / "widget.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    spec_code = spec_p.read_text(encoding="utf-8")
    assert 'getByRole("main")' not in pom_code
    assert "toHaveValue(/.+/)" in spec_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"




def test_v1_1_1_fix2_frame_scoped_observed_index():
    """Fix 2: observed_index counts only peer controls in the exact same frame scope."""
    snap = (
        "Page URL: https://example.com/nested\n"
        "- main:\n"
        "  - button \"Submit\" [ref=e1]\n"
        "  - iframe \"outer\" [ref=e2]:\n"
        "    - button \"Submit\" [ref=f1e1]\n"
        "    - iframe \"inner\" [ref=f1e2]:\n"
        "      - button \"Submit\" [ref=f2e1]\n"
    )
    obs = {
        "status": "observed",
        "initial_snapshot": snap,
        "actions": [
            {
                "sequence": 0,
                "action": {
                    "action": "click",
                    "observation_mode": "interactive",
                    "target_id": 0,
                    "reason": "Click inner frame Submit",
                },
                "target": {"ref": "f2e1", "role": "button", "name": "Submit"},
                "before_snapshot": snap,
                "after_snapshot": snap,
                "before_url": "https://example.com/nested",
                "after_url": "https://example.com/nested",
                "observed_at": "2026-01-01T00:00:00Z",
            }
        ],
    }
    compact = compact_workflow_trace(obs)
    tgt = compact["actions"][0]["target"]
    assert tgt["observed_count"] == 1
    assert tgt["observed_index"] == 0


def test_v1_1_1_fix3_handle_dialog_no_dom_locator_and_chained_dialogs(tmp_path):
    """Fix 3: handle_dialog emits zero DOM locators (passing Rule 8) and chains contiguous dialogs sequentially."""
    s0 = "- main:\n  - button \"Confirm\" [ref=e1]\n"
    s1 = "- main:\n  - button \"Confirm\" [ref=e1]\n  - status \"Confirmed\" [ref=e2]\n"
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/dialogs",
        "final_url": "https://example.com/dialogs",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {"role": "button", "name": "Confirm"},
                "before_url": "https://example.com/dialogs",
                "after_url": "https://example.com/dialogs",
                "before_snapshot": s0,
                "after_snapshot": s1,
            },
            {
                "sequence": 1,
                "action": "handle_dialog",
                "target": {"role": "document", "name": "https://example.com/dialogs"},
                "dialog_action": "accept",
                "before_url": "https://example.com/dialogs",
                "after_url": "https://example.com/dialogs",
            },
            {
                "sequence": 2,
                "action": "handle_dialog",
                "target": {"role": "document", "name": "https://example.com/dialogs"},
                "dialog_action": "accept",
                "before_url": "https://example.com/dialogs",
                "after_url": "https://example.com/dialogs",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/dialogs",
        class_name="DialogsPage",
        test_title="FR-FIX3: Trigger confirm + chained alert.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Accept confirm and chained alert.", "assertion_required": True}],
        base_url="https://example.com/dialogs",
    )
    pom_p = tmp_path / "pages" / "dialogsPage.ts"
    spec_p = tmp_path / "tests" / "dialogs.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    assert "https://example.com/dialogs" not in pom_code
    assert "dialog2: Dialog" in pom_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"




def test_v1_1_1_fix4_preserve_spa_hash_routes_strip_scroll_anchors():
    """Fix 4: ToolGuards.normalize_url preserves #/... SPA routes while stripping #section anchors."""
    u1 = ToolGuards.normalize_url("https://example.com/app/#/manager/list")
    u2 = ToolGuards.normalize_url("https://example.com/app/#/manager/openAccount")
    assert u1 != u2
    assert u1.endswith("#/manager/list")
    assert ToolGuards.normalize_url("https://example.com/docs#top") == "https://example.com/docs"
    assert ToolGuards.normalize_url("https://example.com/docs/#section-2") == "https://example.com/docs"


def test_v1_1_1_fix5_ban_unchanged_static_paragraph_text(tmp_path):
    """Fix 5: Unchanged pre-action static paragraph text on a same-URL workflow is never emitted as WORKFLOW_OUTCOME."""
    s0 = (
        "- main:\n"
        "  - heading \"Async Demo\" [ref=e1]\n"
        "  - paragraph [ref=e2]: Pre-existing page instructions that never change.\n"
        "  - button \"Trigger\" [ref=e3]\n"
    )
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/async",
        "final_url": "https://example.com/async",
        "snapshots": {"initial": s0, "final": s0},
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Trigger"},
                "before_url": "https://example.com/async",
                "after_url": "https://example.com/async",
                "before_snapshot": s0,
                "after_snapshot": s0,
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/async",
        class_name="AsyncPage",
        test_title="FR-FIX5: Click trigger and wait for async result.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify async result appears.", "assertion_required": True}],
        base_url="https://example.com/async",
    )
    pom_p = tmp_path / "pages" / "asyncPage.ts"
    spec_p = tmp_path / "tests" / "async.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    assert "Pre-existing page instructions" not in spec_code
    assert "Async Demo" not in spec_code


def test_v1_1_2_fix1_explicit_intent_async_timeout_20000(tmp_path):
    """v1.1.2 Fix 1: Explicit-intent assertion on async causal-delta node emits { timeout: 20000 }."""
    s0 = "- main:\n  - button \"Fetch\" [ref=e1]\n"
    s1 = "- main:\n  - button \"Fetch\" [ref=e1]\n  - paragraph [ref=e2]: Async payload loaded successfully.\n"
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/async-load",
        "final_url": "https://example.com/async-load",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Fetch"},
                "before_url": "https://example.com/async-load",
                "after_url": "https://example.com/async-load",
                "before_snapshot": s0,
                "after_snapshot": s1,
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/async-load",
        class_name="AsyncLoadPage",
        test_title="FR-V112-1: Click Fetch, wait for async payload, verify Async payload loaded successfully. appears.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Async payload loaded successfully. appears.", "assertion_required": True}],
        base_url="https://example.com/async-load",
    )
    pom_p = tmp_path / "pages" / "asyncLoadPage.ts"
    spec_p = tmp_path / "tests" / "asyncLoad.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    assert "Async payload loaded successfully." in spec_code
    assert "{ timeout: 20000 }" in spec_code


def test_v1_1_2_fix2_outcome_locator_inherits_frame_context(tmp_path):
    """v1.1.2 Fix 2: Outcome text observed inside an iframe inherits the exact frameLocator depth and passes AST validation."""
    s0 = (
        "- iframe [ref=e1]:\n"
        "  - iframe [ref=f1e1]:\n"
        "    - button \"Trigger\" [ref=f2e1]\n"
    )
    s1 = (
        "- iframe [ref=e1]:\n"
        "  - paragraph [ref=f1e9]: Action completed in outer frame\n"
        "  - iframe [ref=f1e1]:\n"
        "    - button \"Trigger\" [ref=f2e1]\n"
    )
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/nested-frames",
        "final_url": "https://example.com/nested-frames",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {
                    "role": "button",
                    "name": "Trigger",
                    "frames": ['iframe[name="outer"]', 'iframe[name="inner"]'],
                },
                "before_url": "https://example.com/nested-frames",
                "after_url": "https://example.com/nested-frames",
                "before_snapshot": s0,
                "after_snapshot": s1,
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/nested-frames",
        class_name="NestedFramesPage",
        test_title="FR-V112-2: Click inside inner frame and verify outer frame text.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Action completed in outer frame is displayed.", "assertion_required": True}],
        base_url="https://example.com/nested-frames",
    )
    pom_p = tmp_path / "pages" / "nestedFramesPage.ts"
    spec_p = tmp_path / "tests" / "nestedFrames.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    assert 'frameLocator("iframe[name=\\"outer\\"]").getByText("Action completed in outer frame"' in pom_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"




def test_v1_1_2_fix3_ablatable_dialog_outcome_assertion(tmp_path):
    """v1.1.2 Fix 3: Native dialog-only outcome emits typed dialogMessages[] capture and ablatable toContain assertion."""
    s0 = "- main:\n  - button \"Confirm\" [ref=e1]\n"
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/confirm-only",
        "final_url": "https://example.com/confirm-only",
        "snapshots": {"initial": s0, "final": s0},
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {"role": "button", "name": "Confirm"},
                "before_url": "https://example.com/confirm-only",
                "after_url": "https://example.com/confirm-only",
                "before_snapshot": s0,
                "after_snapshot": s0,
                "dialog_events": [
                    {"dialog_type": "confirm", "message": "Proceed?", "handled": True, "action": "accept", "prompt_text": None},
                    {"dialog_type": "alert", "message": "Confirmed!", "handled": True, "action": "accept", "prompt_text": None},
                ],
            },
            {
                "sequence": 1,
                "action": "handle_dialog",
                "target": {"role": "document", "name": "https://example.com/confirm-only"},
                "dialog_action": "accept",
                "before_url": "https://example.com/confirm-only",
                "after_url": "https://example.com/confirm-only",
            },
            {
                "sequence": 2,
                "action": "handle_dialog",
                "target": {"role": "document", "name": "https://example.com/confirm-only"},
                "dialog_action": "accept",
                "before_url": "https://example.com/confirm-only",
                "after_url": "https://example.com/confirm-only",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/confirm-only",
        class_name="ConfirmOnlyPage",
        test_title="FR-V112-3: Trigger confirm dialog and accept chained alert.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Accept confirmation dialog and verify result.", "assertion_required": True}],
        base_url="https://example.com/confirm-only",
    )
    pom_p = tmp_path / "pages" / "confirmOnlyPage.ts"
    spec_p = tmp_path / "tests" / "confirmOnly.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    spec_code = spec_p.read_text(encoding="utf-8")
    assert "public readonly dialogMessages: string[] = [];" in pom_code
    assert "this.dialogMessages.push(dialog.message());" in pom_code
    assert "await expect.poll(() => confirmOnlyPage.dialogMessages.join('\\n')).toMatch(/Confirmed!/i);" in spec_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"




def test_v1_1_2_fix4_unrequested_reload_rejected_on_healthy_page(monkeypatch):
    """v1.1.2 Fix 4: Unrequested reload on a healthy page with active controls is rejected with steering feedback."""
    async def _fast_sleep(_s: float) -> None:
        return None
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    snap = (
        "Page URL: https://example.com/overview\n"
        "- main:\n"
        "  - link \"Open Account\" [ref=e1]\n"
    )
    prompts_seen: list[str] = []

    class _SimpleMCP:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []
        async def call_tool(self, name: str, args: dict) -> str:
            self.calls.append((name, dict(args)))
            if name == "browser_snapshot":
                return snap
            return "true"

    mcp = _SimpleMCP()
    decs = iter([
        {"action": "reload", "reason": "Reload overview"},
        {"action": "gap", "reason": "Done testing reload guard"},
    ])

    async def _dec(prompt: str, _schema: dict) -> dict:
        prompts_seen.append(prompt)
        return next(decs)

    asyncio.run(
        FlowExplorerV2Runner(mcp, "https://example.com/overview", decision_fn=_dec).run(
            "https://example.com/overview",
            "Inspect overview and open an account.",
        )
    )
    nav_calls = [args for name, args in mcp.calls if name == "browser_navigate"]
    assert len(nav_calls) == 1  # only initial navigation, reload was blocked
    assert len(prompts_seen) == 2
    assert "UNREQUESTED_RELOAD_REJECTED" in prompts_seen[1]


def test_v1_1_3_fix1_async_poll_dialog_assertion_and_volatile_normalization(tmp_path):
    """v1.1.3 Fix 1: Dialog outcome emits attested await expect.poll(...).toMatch(/.../) with normalized volatile tokens (weekday/ID)."""
    s0 = "- main:\n  - button \"Confirm\" [ref=e1]\n"
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/dialog-norm",
        "final_url": "https://example.com/dialog-norm",
        "snapshots": {"initial": s0, "final": s0},
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {"role": "button", "name": "Confirm"},
                "before_url": "https://example.com/dialog-norm",
                "after_url": "https://example.com/dialog-norm",
                "before_snapshot": s0,
                "after_snapshot": s0,
                "dialog_events": [
                    {"dialog_type": "confirm", "message": "Today is Friday.\nOrder #42 created on 2026-12-08.", "handled": True, "action": "accept", "prompt_text": None},
                ],
            },
            {
                "sequence": 1,
                "action": "handle_dialog",
                "target": {"role": "document", "name": "https://example.com/dialog-norm"},
                "dialog_action": "accept",
                "before_url": "https://example.com/dialog-norm",
                "after_url": "https://example.com/dialog-norm",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/dialog-norm",
        class_name="DialogNormPage",
        test_title="FR-V113-1: Trigger dialog with dynamic weekday/ID and verify.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify dialog confirmation.", "assertion_required": True}],
        base_url="https://example.com/dialog-norm",
    )
    pom_p = tmp_path / "pages" / "dialogNormPage.ts"
    spec_p = tmp_path / "tests" / "dialogNorm.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    poll_lines = [ln for ln in spec_code.splitlines() if "await expect.poll(" in ln]
    assert len(poll_lines) == 1
    poll_line = poll_lines[0]
    assert "dialogNormPage.dialogMessages.join(" in poll_line
    assert ".toMatch(" in poll_line
    assert "Friday" not in poll_line
    assert "42" not in poll_line
    assert "2026-12-08" not in poll_line
    assert "__VRX" not in poll_line


def test_v1_1_3_fix2_dynamic_observed_wait_timeout_and_ablation_kill_classification(tmp_path):
    """v1.1.3 Fix 2: Observed wait duration drives dynamic timeout (ceil(ms*1.5)) and ablation classifies expect timeouts as KILLED."""
    from validators.action_ablation import compute_ablation_test_timeout_ms, classify_ablation_outcome

    s0 = "- main:\n  - button \"Load\" [ref=e1]\n"
    s1 = "- main:\n  - button \"Load\" [ref=e1]\n  - paragraph [ref=e2]: Loaded async payload\n"
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/dyn-wait",
        "final_url": "https://example.com/dyn-wait",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 1,
                "action": "click",
                "target": {"role": "button", "name": "Load"},
                "before_url": "https://example.com/dyn-wait",
                "after_url": "https://example.com/dyn-wait",
                "before_snapshot": s0,
                "after_snapshot": s1,
                "observed_wait_ms": 15000,
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/dyn-wait",
        class_name="DynWaitPage",
        test_title="FR-V113-2: Click Load, wait for async payload, verify Loaded async payload.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Loaded async payload appears.", "assertion_required": True}],
        base_url="https://example.com/dyn-wait",
    )
    pom_p = tmp_path / "pages" / "dynWaitPage.ts"
    spec_p = tmp_path / "tests" / "dynWait.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    # v1.1.4 Fix 3: ceil(15000 * 1.5 / 1000) * 1000 + 5000 = 28000 (+5000ms jitter buffer)
    assert "{ timeout: 28000 }" in spec_code
    assert compute_ablation_test_timeout_ms(spec_code) == 48000
    # Also verify 10000ms observed wait gets +5000ms jitter buffer -> 20000ms
    trace_10s = dict(trace, actions=[dict(trace["actions"][0], observed_wait_ms=10000)])
    ir_10s = compile_trace_to_test_plan_ir(
        module_name="https://example.com/dyn-wait",
        class_name="DynWaitPage",
        test_title="FR-V113-2b: Click Load, wait for async payload, verify Loaded async payload.",
        compact_trace=trace_10s,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Loaded async payload appears.", "assertion_required": True}],
        base_url="https://example.com/dyn-wait",
    )
    pom_10 = tmp_path / "pages" / "dynWait10Page.ts"
    spec_10 = tmp_path / "tests" / "dynWait10.spec.ts"
    emit_test_plan_to_files(ir_10s, str(pom_10), str(spec_10))
    assert "{ timeout: 20000 }" in spec_10.read_text(encoding="utf-8")
    # An expect(locator).toContainText timeout must be classified KILLED, not COUPLED_ACTION_TIMEOUT ERROR
    verdict, coupled = classify_ablation_outcome(
        returncode=1,
        combined_output=(
            "Error: expect(locator).toContainText(expected) failed\n"
            "Timeout 23000ms exceeded.\n"
            "Test timeout of 25000ms exceeded."
        ),
    )
    assert verdict == "KILLED"
    assert coupled is False


def test_v1_1_3_fix3_unnamed_textbox_and_combobox_strict_container_scoping(tmp_path):
    """v1.1.4 Fix 1: Genuine narrow row container passes AST Rule 13 with zero :root; unscoped unnamed controls fail closed."""
    from utils.ir_compiler import build_locator_chain_ir
    from schemas.test_plan_ir import LocatorChainIR, MatchMode

    s0 = (
        "- table [ref=e1]:\n"
        "  - rowgroup [ref=e2]:\n"
        "    - row [ref=e3]:\n"
        "      - cell \"First Name:\" [ref=e4]\n"
        "      - cell [ref=e5]:\n"
        "        - textbox [ref=e6]\n"
    )
    s1 = s0 + "- status [ref=e20]: Profile saved\n"
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/legacy-form",
        "final_url": "https://example.com/legacy-form",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "value": "Alex",
                "target": {
                    "role": "textbox",
                    "name": "",
                    "container": {"role": "row", "anchor": "First Name:"},
                    "container_anchor_text": "First Name:",
                    "observed_count": 1,
                    "observed_index": 0,
                },
                "before_url": "https://example.com/legacy-form",
                "after_url": "https://example.com/legacy-form",
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/legacy-form",
        class_name="LegacyFormPage",
        test_title="FR-V113-3: Fill unnamed textbox in label-bearing row.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Profile saved.", "assertion_required": True}],
        base_url="https://example.com/legacy-form",
    )
    pom_p = tmp_path / "pages" / "legacyFormPage.ts"
    spec_p = tmp_path / "tests" / "legacyForm.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    assert ":root" not in pom_code
    assert (
        'getByRole("row").filter({ hasText: "First Name:" }).getByRole("textbox")' in pom_code
        or 'getByRole("row", { name: /First\\ Name:/i }).getByRole("textbox")' in pom_code
    )
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"



    # Unscoped unnamed combobox and unnamed textbox MUST fail closed under AST Rule 13
    with pytest.raises(ValueError, match="AST Rule 13"):
        LocatorChainIR(property_name="nakedCombo", role="combobox", match_mode=MatchMode.NONE, nth_index=0)
    with pytest.raises(ValueError, match="AST Rule 13"):
        build_locator_chain_ir("nakedCombo", {"role": "combobox", "name": "", "observed_count": 1, "observed_index": 0}, [])
    with pytest.raises(ValueError, match="AST Rule 13"):
        build_locator_chain_ir("nakedBox", {"role": "textbox", "name": "", "observed_count": 1, "observed_index": 0}, [])


def test_v1_1_3_fix4_nested_frame_outcome_uses_step_keyed_snapshots(tmp_path):
    """v1.1.3 Fix 4: Frame-scoped outcome inherits frameLocator even when snapshots dict uses step-prefixed keys."""
    s0 = (
        "- iframe [active] [ref=e27]:\n"
        "  - generic [ref=f1e1]:\n"
        "    - button \"Edit\" [ref=f1e3]\n"
    )
    s1 = (
        "- iframe [active] [ref=e27]:\n"
        "  - generic [ref=f1e1]:\n"
        "    - button \"Edit\" [ref=f1e3]\n"
        "    - generic [ref=f1e7]: \"Button pressed: Edit\"\n"
    )
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/frame-step",
        "final_url": "https://example.com/frame-step",
        "snapshots": {
            "initial https://example.com/frame-step": s0,
            "step_0 https://example.com/frame-step": s1,
        },
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {
                    "role": "button",
                    "name": "Edit",
                    "frames": ['iframe[name="frame-outer"]'],
                },
                "before_url": "https://example.com/frame-step",
                "after_url": "https://example.com/frame-step",
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/frame-step",
        class_name="FrameStepPage",
        test_title="FR-V113-4: Click Edit in outer frame and verify Button pressed: Edit.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Button pressed: Edit is displayed.", "assertion_required": True}],
        base_url="https://example.com/frame-step",
    )
    pom_p = tmp_path / "pages" / "frameStepPage.ts"
    spec_p = tmp_path / "tests" / "frameStep.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    assert 'frameLocator("iframe[name=\\"frame-outer\\"]").getByText("Button pressed: Edit"' in pom_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"


def test_v1_1_4_fix2_semantic_checkbox_binding_immune_to_separate_press_and_hover(tmp_path):
    """v1.1.4 Fix 2: toBeChecked() binds strictly to the checkbox locator, never shifted onto a link by separate press_key or hover."""
    s0 = '- textbox "Add item" [ref=e1]\n'
    s1 = '- textbox "Add item" [ref=e1]: Prepare roadmap\n'
    s2 = (
        '- textbox "Add item" [ref=e1]\n'
        '- listitem [ref=e2]:\n'
        '  - checkbox "Toggle Item" [ref=e3]\n'
        '  - text: Prepare roadmap\n'
        '- link "Completed" [ref=e4]\n'
    )
    s3 = (
        '- textbox "Add item" [ref=e1]\n'
        '- listitem [ref=e2]:\n'
        '  - checkbox "Toggle Item" [checked] [ref=e3]\n'
        '  - text: Prepare roadmap\n'
        '- link "Completed" [ref=e4]\n'
    )
    s4 = (
        '- textbox "Add item" [ref=e1]\n'
        '- listitem [ref=e2]:\n'
        '  - checkbox "Toggle Item" [checked] [ref=e3]\n'
        '  - text: Prepare roadmap\n'
        '  - button "Delete" [ref=e5]\n'
        '- link "Completed" [ref=e4]\n'
    )
    s5 = '- textbox "Add item" [ref=e1]\n'
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/items",
        "final_url": "https://example.com/items#/completed",
        "snapshots": {"initial": s0, "final": s5},
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "type", "text": "Prepare roadmap", "submit": False},
                "value": "Prepare roadmap",
                "target": {"role": "textbox", "name": "Add item"},
                "before_url": "https://example.com/items",
                "after_url": "https://example.com/items",
                "before_snapshot": s0,
                "after_snapshot": s1,
            },
            {
                "sequence": 1,
                "action": {"action": "press_key", "key": "Enter"},
                "key": "Enter",
                "target": {"role": "textbox", "name": "Add item"},
                "before_url": "https://example.com/items",
                "after_url": "https://example.com/items",
                "before_snapshot": s1,
                "after_snapshot": s2,
            },
            {
                "sequence": 2,
                "action": {"action": "click"},
                "target": {"role": "checkbox", "name": "Toggle Item"},
                "before_url": "https://example.com/items",
                "after_url": "https://example.com/items",
                "before_snapshot": s2,
                "after_snapshot": s3,
            },
            {
                "sequence": 3,
                "action": {"action": "click"},
                "target": {"role": "link", "name": "Completed"},
                "before_url": "https://example.com/items",
                "after_url": "https://example.com/items#/completed",
                "before_snapshot": s3,
                "after_snapshot": s3,
            },
            {
                "sequence": 4,
                "action": {"action": "hover"},
                "target": {"role": "checkbox", "name": "Toggle Item"},
                "before_url": "https://example.com/items#/completed",
                "after_url": "https://example.com/items#/completed",
                "before_snapshot": s3,
                "after_snapshot": s4,
            },
            {
                "sequence": 5,
                "action": {"action": "click"},
                "target": {"role": "button", "name": "Delete"},
                "before_url": "https://example.com/items#/completed",
                "after_url": "https://example.com/items#/completed",
                "before_snapshot": s4,
                "after_snapshot": s5,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/items",
        class_name="ItemListPage",
        test_title="FR-V114-2: Create item, toggle completed, filter completed, hover, delete.",
        compact_trace=trace,
        workflow_outcomes=[
            {"outcome_id": "O1", "requested": "Create item, mark completed, filter completed.", "assertion_required": True},
            {"outcome_id": "O2", "requested": "Delete item and verify it no longer exists.", "assertion_required": True},
        ],
        base_url="https://example.com/items",
    )
    pom_p = tmp_path / "pages" / "itemListPage.ts"
    spec_p = tmp_path / "tests" / "itemList.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    spec_code = spec_p.read_text(encoding="utf-8")
    assert "await expect(itemListPage.toggleItemCheckbox).toBeChecked();" in spec_code
    assert "completedLink).toBeChecked()" not in spec_code


def test_v1_1_4_fix4_assertion_manifest_counts_expect_poll_to_match():
    """v1.1.4 Fix 4: assertion_manifest.js recognizes await expect.poll(...).toMatch(/.../i) as a meaningful attested assertion."""
    spec_src = (
        "import { expect, test } from '@playwright/test';\n"
        "import { AlertsPage } from '../pages/alertsPage';\n"
        "test('confirm dialog', async ({ page }) => {\n"
        "  const alertsPage = new AlertsPage(page);\n"
        "  await alertsPage.executeWorkflow();\n"
        "  // [PROVENANCE: EXPLICIT_INTENT] O1: Verify dialog confirmation\n"
        "  await expect.poll(() => alertsPage.dialogMessages.join('\\n')).toMatch(/Today\\s+is\\s+\\w+\\./i);\n"
        "});\n"
    )
    res = subprocess.run(
        ["node", "validators/assertion_manifest.js"],
        input=spec_src,
        capture_output=True,
        text=True,
        check=True,
    )
    manifest = json.loads(res.stdout)
    assert manifest["quality_passed"] is True
    assert len(manifest["tests"]) == 1
    assertions = manifest["tests"][0]["assertions"]
    assert len(assertions) == 1
    assert assertions[0]["matcher"] == "toMatch"
    assert assertions[0]["poll"] is True
    assert assertions[0]["awaited"] is True
    assert assertions[0]["meaningful"] is True






def test_v1_1_4b_evidence_reporter_suppresses_poll_child_step_via_parent_chain(tmp_path):
    """v1.1.4b: Playwright's internal child step of expect.poll(...) has no location; it must be
    suppressed via TestStep.parent (not title/column strings) while real top-level expects still count."""
    import os
    import shutil

    repo = Path(__file__).resolve().parents[1]
    run_dir = tmp_path / "run"
    tests_dir = run_dir / "tests"
    tests_dir.mkdir(parents=True)
    spec = tests_dir / "poll.spec.ts"
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('poll and plain', async () => {\n"
        "  const state = { dirs: [] as string[] };\n"
        "  setTimeout(() => state.dirs.push(process.cwd()), 50);\n"
        "  // [PROVENANCE: EXPLICIT_INTENT] O1\n"
        "  await expect.poll(() => process.cwd() + state.dirs.join('\\n')).toMatch(/\\w+/);\n"
        "  // [PROVENANCE: EXPLICIT_INTENT] O2\n"
        "  await expect(process.uptime()).toBeGreaterThan(0);\n"
        "});\n",
        encoding="utf-8",
    )
    closure = subprocess.run(["node", "validators/source_closure.js", str(spec)], cwd=repo,
                             capture_output=True, text=True, check=True)
    plan = run_dir / "source-plan.json"
    plan.write_text(json.dumps({"run_id": "r1", "source_closures": {str(spec.resolve()): json.loads(closure.stdout)}}),
                    encoding="utf-8")
    cfg = tmp_path / "playwright.config.cjs"
    cfg.write_text(f"module.exports = {{ testDir: {json.dumps(str(tests_dir))} }};\n", encoding="utf-8")
    report = run_dir / "execution.json"
    env = dict(os.environ,
               NODE_PATH=str(repo / "node_modules"), QA_RUN_ID="r1", QA_RUN_DIR=str(run_dir),
               QA_EVIDENCE_PATH=str(report), QA_SOURCE_PLAN_PATH=str(plan))
    res = subprocess.run(
        ["node", str(repo / "node_modules" / "@playwright" / "test" / "cli.js"), "test", "-c", str(cfg),
         "--reporter=" + str(repo / "validators" / "evidence_reporter.ts")],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False,
    )
    assert report.exists(), f"No evidence written: {res.stdout}\n{res.stderr}"
    data = json.loads(report.read_text(encoding="utf-8"))
    entry = data["tests"][0]
    assert entry["status"] == "passed"
    assert entry["unmatched_assertions"] == 0
    assert [a["matcher"] for a in entry["assertions"]] == ["toMatch", "toBeGreaterThan"]
    assert all(a["meaningful"] and not a["failed"] for a in entry["assertions"])
