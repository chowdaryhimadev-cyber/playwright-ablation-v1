"""v1.2 Step 1 TDD Suite: Authoritative Live captured_locator with Uniqueness Check & AST Rule 13 Scoping."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest


def test_v1_2_live_captured_locator_authoritative_bypasses_offline_rederivation(tmp_path):
    """Test 1: Verified live captured_locator (count==1) is authoritative and bypasses misleading offline observed_index."""
    from utils.ir_compiler import build_locator_chain_ir, compile_trace_to_test_plan_ir, emit_test_plan_to_files

    target = {
        "role": "button",
        "name": "Submit",
        "captured_locator": "getByTestId('checkout-btn')",
        "captured_locator_count": 1,
        "captured_locator_verified": True,
        "observed_count": 3,
        "observed_index": 2,
    }
    loc = build_locator_chain_ir("submitButton", target, [])
    assert loc.locator_source == "live_captured"
    assert loc.match_mode.value == "test_id"
    assert loc.value == "checkout-btn"
    assert loc.nth_index is None

    # Also verify string-coerced target metadata ('True' / '1' from FlowActionRecord.target dict[str, str])
    str_target = dict(target, captured_locator_verified="True", captured_locator_count="1")
    loc_str = build_locator_chain_ir("submitButtonStr", str_target, [])
    assert loc_str.locator_source == "live_captured"
    assert loc_str.match_mode.value == "test_id"

    s0 = '- main:\n  - button "Submit" [ref=e1]\n'
    s1 = '- main:\n  - button "Submit" [ref=e1]\n  - status [ref=e2]: Order confirmed\n'
    trace = {
        "status": "observed",
        "entry_url": "https://example.com/checkout",
        "final_url": "https://example.com/checkout",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": target,
                "before_url": "https://example.com/checkout",
                "after_url": "https://example.com/checkout",
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/checkout",
        class_name="CheckoutPage",
        test_title="FR-V12-1: Click checkout button using live test id.",
        compact_trace=trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Order confirmed.", "assertion_required": True}],
        base_url="https://example.com/checkout",
    )
    pom_p = tmp_path / "pages" / "checkoutPage.ts"
    spec_p = tmp_path / "tests" / "checkout.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    assert 'getByTestId("checkout-btn")' in pom_code
    assert ".nth(2)" not in pom_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"


def test_v1_2_live_captured_locator_multi_match_rejected_and_falls_back():
    """Test 2: Multi-match captured_locator (count > 1 / verified=False) is rejected and falls back to offline resolution."""
    from utils.ir_compiler import build_locator_chain_ir

    target = {
        "role": "button",
        "name": "Add",
        "captured_locator": "getByRole('button', { name: 'Add' })",
        "captured_locator_count": 3,
        "captured_locator_verified": False,
        "container": {"role": "row", "anchor": "Widget Alpha"},
        "container_anchor_text": "Widget Alpha",
        "observed_count": 3,
        "observed_index": 1,
    }
    loc = build_locator_chain_ir("addButton", target, [])
    assert loc.locator_source == "offline_fallback"
    assert loc.container is not None
    assert loc.container.role == "row"
    assert loc.container.has_text == "Widget Alpha"


def test_v1_2_captured_locator_parser_rejects_raw_css_xpath_root_and_injection():
    """Test 3: Strict allowlist parser rejects raw CSS, XPath, :root/html/body, template literals, and injection."""
    from utils.locator_parser import parse_raw_locator_expr

    bad_exprs = [
        "locator('#btn-123')",
        "locator('//button[@id=1]')",
        "locator('xpath=//input')",
        "locator(':root').getByRole('textbox')",
        "locator('html').getByRole('button', { name: 'Go' })",
        "locator('body').getByText('Hello')",
        "locator('div > input:nth-child(2)')",
        "getByRole('button', { name: 'Go' }); process.exit(1)",
        "getByRole('button', { name: `Go` })",
    ]
    for bad_expr in bad_exprs:
        assert parse_raw_locator_expr(bad_expr) is None, f"Should have rejected: {bad_expr}"


def test_v1_2_live_naked_interactive_role_scoped_to_narrow_container_passes_rule13(tmp_path):
    """Test 4: Naked getByRole('textbox') is scoped to narrow enclosing row live and passes Rule 13; without container it fails closed."""
    from agents.explorer_v2.perception import LosslessPerception
    from utils.ir_compiler import build_locator_chain_ir, compile_trace_to_test_plan_ir, emit_test_plan_to_files

    class _FakeMCP:
        def __init__(self, count_map: dict[str, int], generated: str) -> None:
            self.count_map = count_map
            self.generated = generated
            self.calls: list[tuple[str, dict]] = []

        async def call_tool(self, name: str, args: dict) -> str:
            self.calls.append((name, dict(args)))
            if name == "browser_generate_locator":
                return f"### Result\n`{self.generated}`\n### Ran"
            if name == "browser_run_code_unsafe":
                code = str(args.get("code") or "")
                for expr, cnt in self.count_map.items():
                    if expr in code:
                        return f"### Result\n{cnt}\n### Ran"
                return "### Result\n0\n### Ran"
            return ""

    # Case A: Narrow enclosing row exists -> capture-time scoping rewrites & verifies count==1
    scoped_canonical = 'getByRole("row").filter({ hasText: "First Name:" }).getByRole("textbox")'
    mcp_a = _FakeMCP(
        count_map={
            scoped_canonical: 1,
            'getByRole("textbox")': 1,
        },
        generated="getByRole('textbox')",
    )
    perc_a = LosslessPerception(mcp_a, "https://example.com/form")
    target_a = {
        "ref": "e6",
        "role": "textbox",
        "name": "",
        "container": {"role": "row", "anchor": "First Name:"},
        "container_anchor_text": "First Name:",
    }
    asyncio.run(perc_a.capture_and_verify_locator(target_a))
    assert target_a["captured_locator_verified"] is True
    assert target_a["captured_locator_count"] == 1
    assert target_a["captured_locator"] == scoped_canonical

    loc_a = build_locator_chain_ir("firstNameTextbox", target_a, [])
    assert loc_a.locator_source == "live_captured"
    assert loc_a.container is not None
    assert loc_a.container.role == "row"
    assert loc_a.container.has_text == "First Name:"

    # Compile + emit + AST validate
    s0 = '- table:\n  - row:\n    - cell "First Name:"\n    - cell:\n      - textbox [ref=e6]\n'
    s1 = s0 + '- status: Saved\n'
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/form",
        class_name="FormPage",
        test_title="FR-V12-4: Fill unnamed row-scoped textbox.",
        compact_trace={
            "status": "observed",
            "entry_url": "https://example.com/form",
            "final_url": "https://example.com/form",
            "snapshots": {"initial": s0, "final": s1},
            "actions": [
                {
                    "sequence": 0,
                    "action": "type",
                    "value": "Alex",
                    "target": target_a,
                    "before_url": "https://example.com/form",
                    "after_url": "https://example.com/form",
                }
            ],
        },
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Saved.", "assertion_required": True}],
        base_url="https://example.com/form",
    )
    pom_p = tmp_path / "pages" / "formPage.ts"
    spec_p = tmp_path / "tests" / "form.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"

    # Case B: No narrow container -> MUST fail closed under AST Rule 13
    mcp_b = _FakeMCP(count_map={'getByRole("textbox")': 1}, generated="getByRole('textbox')")
    perc_b = LosslessPerception(mcp_b, "https://example.com/form")
    target_b = {"ref": "e6", "role": "textbox", "name": ""}
    asyncio.run(perc_b.capture_and_verify_locator(target_b))
    assert target_b.get("captured_locator_verified") is False
    with pytest.raises(ValueError, match="AST Rule 13"):
        build_locator_chain_ir("nakedTextbox", target_b, [])


def test_v1_2_live_captured_locator_preserves_nested_frame_chain(tmp_path):
    """Test 5: perception.py accepts frameLocator(...) prefix and parser preserves multi-hop nested frames cleanly."""
    from agents.explorer_v2.perception import LosslessPerception
    from utils.ir_compiler import build_locator_chain_ir, compile_trace_to_test_plan_ir, emit_test_plan_to_files

    nested_raw = "frameLocator('iframe[name=\"outer\"]').frameLocator('iframe[name=\"inner\"]').getByRole('button', { name: 'Edit', exact: true })"
    nested_canonical = 'frameLocator("iframe[name=\\"outer\\"]").frameLocator("iframe[name=\\"inner\\"]").getByRole("button", { name: "Edit", exact: true })'

    class _FrameMCP:
        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_generate_locator":
                return f"### Result\n`{nested_raw}`\n### Ran"
            if name == "browser_run_code_unsafe":
                return "### Result\n1\n### Ran"
            return ""

    perc = LosslessPerception(_FrameMCP(), "https://example.com/frames")
    target = {"ref": "f2e3", "role": "button", "name": "Edit"}
    asyncio.run(perc.capture_and_verify_locator(target))
    assert target["captured_locator_verified"] is True
    assert target["captured_locator_count"] == 1
    assert target["captured_locator"] == nested_canonical

    loc = build_locator_chain_ir("editButton", target, [])
    assert loc.locator_source == "live_captured"
    assert len(loc.frames) == 2
    assert loc.frames[0].name == "outer"
    assert loc.frames[1].name == "inner"

    s0 = '- iframe [ref=e1]:\n  - iframe [ref=f1e1]:\n    - button "Edit" [ref=f2e3]\n'
    s1 = s0 + '    - status: Edited\n'
    ir = compile_trace_to_test_plan_ir(
        module_name="https://example.com/frames",
        class_name="NestedFramePage",
        test_title="FR-V12-5: Click Edit inside nested frames.",
        compact_trace={
            "status": "observed",
            "entry_url": "https://example.com/frames",
            "final_url": "https://example.com/frames",
            "snapshots": {"initial": s0, "final": s1},
            "actions": [
                {
                    "sequence": 0,
                    "action": "click",
                    "target": target,
                    "before_url": "https://example.com/frames",
                    "after_url": "https://example.com/frames",
                }
            ],
        },
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Verify Edited.", "assertion_required": True}],
        base_url="https://example.com/frames",
    )
    pom_p = tmp_path / "pages" / "nestedFramePage.ts"
    spec_p = tmp_path / "tests" / "nestedFrame.spec.ts"
    emit_test_plan_to_files(ir, str(pom_p), str(spec_p))
    pom_code = pom_p.read_text(encoding="utf-8")
    assert 'frameLocator("iframe[name=\\"outer\\"]").frameLocator("iframe[name=\\"inner\\"]").getByRole("button", { name: "Edit", exact: true })' in pom_code
    res = subprocess.run(
        ["node", "validators/ast_validator.js", str(pom_p), str(spec_p)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"AST validator failed: {res.stdout}\n{res.stderr}"


def test_v1_2_first_and_nth_count_illusion_rejected_when_base_locator_ambiguous():
    """Test 6: Stripping .first()/.nth() before count() catches ambiguous base locators (count==3) instead of trusting .first().count()==1."""
    from agents.explorer_v2.perception import LosslessPerception

    seen_codes: list[str] = []

    class _AmbiguousMCP:
        async def call_tool(self, name: str, args: dict) -> str:
            if name == "browser_generate_locator":
                return "### Result\n`getByRole('button', { name: 'Add' }).first()`\n### Ran"
            if name == "browser_run_code_unsafe":
                code = str(args.get("code") or "")
                seen_codes.append(code)
                # If .first() were NOT stripped, Playwright would return 1; on un-indexed base, it returns 3!
                if ".first()" in code or ".nth(" in code:
                    return "### Result\n1\n### Ran"
                return "### Result\n3\n### Ran"
            return ""

    perc = LosslessPerception(_AmbiguousMCP(), "https://example.com/items")
    target = {"ref": "e9", "role": "button", "name": "Add"}
    asyncio.run(perc.capture_and_verify_locator(target))
    assert seen_codes, "Expected browser_run_code_unsafe to be invoked for count() verification"
    assert all(".first()" not in c and ".nth(" not in c for c in seen_codes)
    assert target["captured_locator_verified"] is False
    assert target["captured_locator_count"] == 3
