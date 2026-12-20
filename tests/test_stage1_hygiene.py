"""Unit tests for Stage-1 (Explore + Trace) clean-room hygiene safeguards."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from agents.explorer_v2.perception import LosslessPerception, ObservedState
from agents.explorer_v2.runner import FlowExplorerV2Runner
from agents.explorer_v2.stage1_hygiene import (
    build_custom_popover_select_js,
    build_region_aware_rendered_js,
    compact_ax_lines,
    extract_http_status,
    extract_page_title,
    is_fatal_landing_error,
    strip_pua_icons,
)
from utils.trace_synthesis import compact_workflow_trace


def test_compact_ax_lines_bounds_80k_tree_and_preserves_dialog_and_refs():
    header = "### Page\n- Page URL: https://example.test/issues\n- Page Title: Issues\n### Snapshot\n```yaml\n"
    rows = []
    # Empty structural wrapper noise
    rows.append("- generic:")
    rows.append("  - generic:")
    rows.append("    - generic:")
    # Active dialog that must be preserved
    rows.append('- dialog "Filter Labels" [ref=e_dlg]:')
    rows.append('  - menuitemcheckbox "bug" [ref=e_bug] [checked]')
    # Dense 180-row list (>80,000 chars)
    rows.append('- list "Items" [ref=e_list]:')
    for i in range(180):
        extra_ref = "e_target_row" if i == 150 else f"e_row_{i}"
        rows.append(f'  - listitem [ref={extra_ref}]:')
        rows.append(f'    - link "Issue #{i} — ' + ("detailed description token " * 14) + f'" [ref=e_lnk_{i}]')
        rows.append(f'    - button "Open actions {i}" [ref=e_btn_{i}]')
    snapshot = header + "\n".join(rows) + "\n```"
    assert len(snapshot) > 80000

    compacted = compact_ax_lines(
        snapshot,
        keep_text=True,
        max_siblings_per_container=6,
        max_chars=12000,
        preserve_refs={"e_target_row"},
    )
    assert len(compacted) <= 12000
    assert 'dialog "Filter Labels"' in compacted
    assert "e_target_row" in compacted
    assert "more sibling items compacted" in compacted


def test_region_tagging_semantic_and_non_landmark_sibling_fallback():
    # Case A: Semantic <aside> vs <main>
    before_rendered = {
        "url": "https://example.test/shop",
        "active_modal": False,
        "text": "Catalog\nSidebar Count (5)\nWidget A",
        "regions": {
            "main": ["Catalog", "Widget A"],
            "complementary": ["Sidebar Count (5)"],
            "dialog": [],
            "navigation": [],
            "banner": [],
            "contentinfo": [],
            "other": [],
        },
        "blocks": [],
    }
    after_rendered = {
        "url": "https://example.test/shop",
        "active_modal": False,
        "text": "Catalog\nSidebar Count (4)\nWidget A\nAdded to Cart",
        "regions": {
            "main": ["Catalog", "Widget A", "Added to Cart"],
            "complementary": ["Sidebar Count (4)"],
            "dialog": [],
            "navigation": [],
            "banner": [],
            "contentinfo": [],
            "other": [],
        },
        "blocks": [],
    }
    obs_semantic = {
        "status": "observed",
        "initial_snapshot": '- main:\n  - button "Add Widget" [ref=e1]\n- complementary:\n  - text: Sidebar Count (5)',
        "initial_rendered": json.dumps(before_rendered),
        "actions": [
            {
                "sequence": 1,
                "action": {
                    "action": "click",
                    "target_id": 0,
                    "reason": "Add widget to cart",
                },
                "target": {"id": "0", "role": "button", "name": "Add Widget", "ref": "e1"},
                "observed_at": "2026-12-20T00:00:00Z",
                "before_url": "https://example.test/shop",
                "after_url": "https://example.test/shop",
                "before_snapshot": '- main:\n  - button "Add Widget" [ref=e1]\n- complementary:\n  - text: Sidebar Count (5)',
                "after_snapshot": '- main:\n  - button "Add Widget" [ref=e1]\n  - text: Added to Cart\n- complementary:\n  - text: Sidebar Count (4)',
                "before_rendered": json.dumps(before_rendered),
                "after_rendered": json.dumps(after_rendered),
            }
        ],
    }
    res_sem = compact_workflow_trace(obs_semantic)
    r_delta = res_sem["actions"][0]["rendered_text_delta"]
    assert r_delta["target_region"] == "main"
    assert "Added to Cart" in r_delta["same_region_added"]
    assert "Sidebar Count (4)" in r_delta["other_region_added"]
    assert "complementary" in r_delta["by_region"]

    # Case B: Non-landmark div-only sibling blocks (no <main>/<aside>)
    before_blocks = {
        "url": "https://example.test/products",
        "active_modal": False,
        "text": "(5) BrandX\nSearch Product\nItem One",
        "regions": {"main": [], "complementary": [], "dialog": [], "navigation": [], "banner": [], "contentinfo": [], "other": ["(5) BrandX", "Search Product", "Item One"]},
        "blocks": [
            {"id": "block_0", "landmark": "other", "lines": ["(5) BrandX"]},
            {"id": "block_1", "landmark": "other", "lines": ["Search Product", "Item One"]},
        ],
    }
    after_blocks = {
        "url": "https://example.test/products",
        "active_modal": False,
        "text": "(4) BrandX\nSearch Product\nItem One\nIn Cart",
        "regions": {"main": [], "complementary": [], "dialog": [], "navigation": [], "banner": [], "contentinfo": [], "other": ["(4) BrandX", "Search Product", "Item One", "In Cart"]},
        "blocks": [
            {"id": "block_0", "landmark": "other", "lines": ["(4) BrandX"]},
            {"id": "block_1", "landmark": "other", "lines": ["Search Product", "Item One", "In Cart"]},
        ],
    }
    obs_blocks = {
        "status": "observed",
        "initial_snapshot": '- generic:\n  - button "Item One" [ref=e2]',
        "initial_rendered": json.dumps(before_blocks),
        "actions": [
            {
                "sequence": 1,
                "action": {
                    "action": "click",
                    "target_id": 0,
                    "reason": "Select item one",
                },
                "target": {"id": "0", "role": "button", "name": "Item One", "ref": "e2"},
                "observed_at": "2026-12-20T00:00:00Z",
                "before_url": "https://example.test/products",
                "after_url": "https://example.test/products",
                "before_snapshot": '- generic:\n  - button "Item One" [ref=e2]',
                "after_snapshot": '- generic:\n  - button "Item One" [ref=e2]\n  - text: In Cart',
                "before_rendered": json.dumps(before_blocks),
                "after_rendered": json.dumps(after_blocks),
            }
        ],
    }
    res_blk = compact_workflow_trace(obs_blocks)
    b_delta = res_blk["actions"][0]["rendered_text_delta"]
    assert b_delta["target_region"] == "block_1"
    assert "In Cart" in b_delta["same_region_added"]
    assert "(4) BrandX" in b_delta["other_region_added"]

    # Case C: Verify rendered JS contains topmost aria-modal isolation logic
    js_src = build_region_aware_rendered_js()
    assert 'aria-modal="true"' in js_src
    assert "topmostModal" in js_src


def test_select_routing_native_vs_custom_aria_popover():
    class _StubMCP:
        def __init__(self):
            self.calls: list[tuple[str, dict]] = []

        async def call_tool(self, name: str, args: dict | None = None):
            self.calls.append((name, dict(args or {})))
            if name == "browser_evaluate":
                return '### Result\n{"ok": true, "method": "custom_aria_popover", "value": "Status: Confirmed"}'
            if name == "browser_snapshot":
                return '### Page\n- Page URL: https://example.test/issues\n### Snapshot\n```yaml\n- button "Labels" [ref=e10]\n```'
            return "ok"

    # 1. Non-native ARIA popover trigger (no entry in before_state.select_options)
    mcp_custom = _StubMCP()
    perc_custom = LosslessPerception(mcp_custom, "https://example.test/issues")
    before_custom = ObservedState(
        url="https://example.test/issues",
        snapshot='- button "Labels" [ref=e10]',
        controls=[{"id": 0, "ref": "e10", "role": "button", "name": "Labels"}],
        select_options={},
    )
    asyncio.run(
        perc_custom.execute_action(
            action="select",
            target={"id": 0, "ref": "e10", "role": "button", "name": "Labels"},
            before_state=before_custom,
            current_url="https://example.test/issues",
            option_value="Status: Confirmed",
        )
    )
    called_tools_custom = [c[0] for c in mcp_custom.calls]
    assert "browser_select_option" not in called_tools_custom
    assert "browser_click" in called_tools_custom
    assert "browser_evaluate" in called_tools_custom

    # Verify custom popover JS covers all required ARIA item roles
    pop_js = build_custom_popover_select_js("Labels", "Status: Confirmed")
    for role_tok in ('[role="option"]', '[role="menuitem"]', '[role="menuitemcheckbox"]', '[role="menuitemradio"]', '[role="checkbox"]', '[role="button"]'):
        assert role_tok in pop_js

    # 2. Confirmed native <select> control (combobox backed by select_options)
    mcp_native = _StubMCP()
    perc_native = LosslessPerception(mcp_native, "https://example.test/form")
    before_native = ObservedState(
        url="https://example.test/form",
        snapshot='- combobox "Category" [ref=e20]',
        controls=[{"id": 0, "ref": "e20", "role": "combobox", "name": "Category", "options": ["Travel", "Meals"]}],
        select_options={"Category": {"first_options": [{"text": "Travel", "value": "travel"}]}},
    )
    asyncio.run(
        perc_native.execute_action(
            action="select",
            target={"id": 0, "ref": "e20", "role": "combobox", "name": "Category", "options": ["Travel", "Meals"]},
            before_state=before_native,
            current_url="https://example.test/form",
            option_value="Travel",
        )
    )
    called_tools_native = [c[0] for c in mcp_native.calls]
    assert "browser_select_option" in called_tools_native


def test_http_status_and_fatal_landing_error_fast_fail():
    snap_526 = (
        "### Page\n"
        "- Page URL: https://broken.example.test/\n"
        "- Page Title: broken.example.test | 526: Invalid SSL certificate\n"
        "- HTTP status: 526\n"
        "### Snapshot\n```yaml\n- banner:\n  - heading \"526\"\n```"
    )
    assert extract_http_status(snap_526) == 526
    assert extract_page_title(snap_526) == "broken.example.test | 526: Invalid SSL certificate"
    assert is_fatal_landing_error("https://broken.example.test/", 526, "526: Invalid SSL certificate", []) == "HTTP_526_ON_LANDING"
    assert is_fatal_landing_error("https://broken.example.test/", 503, "Service Unavailable", []) == "HTTP_503_ON_LANDING"
    assert is_fatal_landing_error("https://broken.example.test/", 429, "Too Many Requests", []) == "HTTP_429_RATE_LIMITED"
    assert is_fatal_landing_error("chrome-error://chromewebdata/", None, "", []) == "BROWSER_ERROR_PAGE"

    # Normal login walls (200 / 302 / 401 with login controls) MUST NOT fast-fail
    login_controls = [{"role": "textbox", "name": "Username"}, {"role": "button", "name": "Sign In"}]
    assert is_fatal_landing_error("https://app.example.test/login", 200, "Sign In", login_controls) is None
    assert is_fatal_landing_error("https://app.example.test/login", 401, "Sign In", login_controls) is None

    # End-to-end runner fast-fail on HTTP 526 without spending LLM calls
    mcp = AsyncMock()
    mcp.call_tool = AsyncMock(side_effect=["navigated", snap_526])
    llm_called = False

    async def _fail_if_called(prompt: str, schema: dict):
        nonlocal llm_called
        llm_called = True
        raise AssertionError("LLM must not be invoked on fatal landing HTTP 526")

    runner = FlowExplorerV2Runner(mcp=mcp, base_url="https://broken.example.test", decision_fn=_fail_if_called)
    out = asyncio.run(runner.run("https://broken.example.test", "Navigate and add an item", timeout_s=30.0))
    assert not llm_called
    assert out["status"] == "gap"
    assert out.get("failure_class") == "INFRA_ERROR"
    assert "HTTP_526_ON_LANDING" in str(out.get("gap") or "")


def test_strip_pua_icons_and_parse_controls_clean_name():
    assert strip_pua_icons("\ue8f8 Products") == "Products"
    assert strip_pua_icons("\uf067   Kids  ") == "Kids"
    assert strip_pua_icons("ue8f8 Products") == "Products"
    assert strip_pua_icons("  Add   to   Cart  ") == "Add to Cart"

    snap = (
        "### Page\n- Page URL: https://shop.example.test/\n### Snapshot\n```yaml\n"
        '- link "\ue8f8 Products" [ref=e17] [cursor=pointer]:\n'
        '  - /url: /products\n'
        '  - text: Products\n'
        "```"
    )
    perc = LosslessPerception(AsyncMock(), "https://shop.example.test")
    controls = perc.parse_controls(snap, "https://shop.example.test")
    assert len(controls) == 1
    assert controls[0]["name"] == "Products"
    assert "\ue8f8" not in controls[0]["name"]
    assert "ue8f8" not in controls[0]["name"]

    # Also verify generate_locator strips PUA icon glyphs from MCP-generated locators
    mcp_loc = AsyncMock()
    mcp_loc.call_tool = AsyncMock(return_value="### Result\npage.getByRole('link', { name: '\\ue8f8 Products', exact: true })")
    perc_loc = LosslessPerception(mcp_loc, "https://shop.example.test")
    loc = asyncio.run(perc_loc.generate_locator({"ref": "e17", "name": "Products"}))
    assert loc == "getByRole('link', { name: 'Products' })"
