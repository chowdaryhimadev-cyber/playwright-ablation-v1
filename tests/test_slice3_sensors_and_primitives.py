"""
tests/test_slice3_sensors_and_primitives.py
=========================================
Slice 3 TDD tests covering:
1. Playwright MCP '### Modal state' dialog + fileChooser routing & temp file auto-staging
2. Hoverable img/figure candidates & off-viewport accessibility skip-link filtering
3. Open Shadow DOM visibility mutation detection in observed deltas
4. drag_and_drop -> DRAG_TO -> .dragTo(...) TypeScript emission
5. contenteditable -> .pressSequentially(...) and chained frame_chain -> .frameLocator(...)
"""

from pathlib import Path
from unittest.mock import AsyncMock
import pytest

from agents.flow_explorer import FlowExplorer
from schemas.test_plan_ir import ActionKind
from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files


@pytest.mark.asyncio
async def test_mcp_modal_state_routes_dialog_and_file_chooser():
    """Verify FlowExplorer routes MCP ### Modal state responses to dialog/file_upload handlers."""
    explorer = FlowExplorer(base_url="https://example.com", use_auth=False, headless=True)
    explorer.mcp = AsyncMock()

    created_upload_paths: list[Path] = []
    try:
        # (a) Native JS confirm modal state -> browser_handle_dialog(accept=True)
        confirm_response = (
            "### Ran Playwright code\n"
            "### Modal state\n"
            '- ["confirm" dialog with message "Are you sure?"]: can be handled by browser_handle_dialog\n'
        )
        explorer.mcp.call_tool.return_value = "### Result\nDialog handled\n"

        dialog_actions = await explorer._handle_mcp_modal_state(
            confirm_response,
            intent="Click Delete and confirm dialog",
            trigger_target={"role": "button", "name": "Delete"},
        )

        explorer.mcp.call_tool.assert_any_call("browser_handle_dialog", {"accept": True})
        assert len(dialog_actions) == 1
        assert dialog_actions[0]["action"] == "handle_dialog"
        assert dialog_actions[0]["dialog_action"] == "accept"

        # (b) File chooser modal state -> auto-stage real temp file + browser_file_upload
        explorer.mcp.call_tool.reset_mock()
        file_chooser_response = (
            "### Ran Playwright code\n"
            "### Modal state\n"
            "- [File chooser]: can be handled by browser_file_upload\n"
        )
        upload_actions = await explorer._handle_mcp_modal_state(
            file_chooser_response,
            intent="Upload profile avatar image",
            trigger_target={"role": "button", "name": "Upload File"},
            accept_hint=".png",
        )

        upload_calls = [
            c for c in explorer.mcp.call_tool.call_args_list
            if c.args and c.args[0] == "browser_file_upload"
        ]
        assert len(upload_calls) == 1
        staged_paths = upload_calls[0].args[1]["paths"]
        assert len(staged_paths) == 1
        staged_file = Path(staged_paths[0])
        created_upload_paths.append(staged_file)
        assert staged_file.exists() and staged_file.stat().st_size > 0
        assert staged_file.suffix == ".png"

        assert len(upload_actions) == 1
        assert upload_actions[0]["action"] in ("file_upload", "set_input_files")
        assert upload_actions[0]["files"] == [str(staged_file)]
    finally:
        for p in created_upload_paths:
            try:
                p.unlink(missing_ok=True)
                p.parent.rmdir()
            except Exception:
                pass


def test_hover_includes_img_figure_and_filters_offscreen_skip_link():
    """Verify img/figure hover targets are preserved for hover intent and off-viewport skip links are dropped."""
    from agents.flow_explorer import filter_candidate_targets

    candidates = [
        {
            "id": 0,
            "ref": "e1",
            "role": "link",
            "name": "Skip to main content",
            "off_viewport": True,
            "box_w": 1.0,
            "box_h": 1.0,
        },
        {
            "id": 1,
            "ref": "e2",
            "role": "img",
            "name": "User avatar preview",
        },
        {
            "id": 2,
            "ref": "e3",
            "role": "figure",
            "name": "Product gallery card",
        },
        {
            "id": 3,
            "ref": "e4",
            "role": "button",
            "name": "Continue",
        },
    ]

    filtered = filter_candidate_targets(candidates, intent="Hover over the user avatar preview to reveal caption")
    roles_and_names = [(t["role"], t["name"]) for t in filtered]

    assert ("link", "Skip to main content") not in roles_and_names
    assert ("img", "User avatar preview") in roles_and_names
    assert ("figure", "Product gallery card") in roles_and_names
    assert ("button", "Continue") in roles_and_names


def test_shadow_dom_mutation_detected_in_delta():
    """Verify elements revealed or added inside an open shadowRoot are surfaced in the observed delta."""
    from agents.flow_explorer import extract_shadow_dom_visibility_delta

    before_shadow = [
        {"host_tag": "custom-tooltip", "tag": "div", "role": "tooltip", "text": "Saved confirmation", "visible": False},
        {"host_tag": "custom-nav", "tag": "button", "role": "button", "text": "Menu", "visible": True},
    ]
    after_shadow = [
        {"host_tag": "custom-tooltip", "tag": "div", "role": "tooltip", "text": "Saved confirmation", "visible": True},
        {"host_tag": "custom-nav", "tag": "button", "role": "button", "text": "Menu", "visible": True},
        {"host_tag": "custom-toast", "tag": "status", "role": "status", "text": "Changes synced", "visible": True},
    ]

    delta = extract_shadow_dom_visibility_delta(before_shadow, after_shadow)
    assert delta["changed"] is True
    revealed_texts = {item["text"] for item in delta["revealed"]}
    added_texts = {item["text"] for item in delta["added"]}
    assert "Saved confirmation" in revealed_texts
    assert "Changes synced" in added_texts


def test_drag_and_drop_compiles_to_playwright_drag_to(tmp_path: Path):
    """Verify drag_and_drop actions compile to ActionKind.DRAG_TO and emit .dragTo(...)."""
    trace = {
        "actions": [
            {
                "action": "drag_and_drop",
                "target": {"role": "listitem", "name": "Draggable Item"},
                "destination": {"role": "region", "name": "Drop Zone"},
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="kanban",
        class_name="KanbanPage",
        test_title="Drag item to target zone",
        compact_trace=trace,
        base_url="https://example.com/kanban",
    )
    steps = plan.methods[0].steps
    assert any(s.kind == ActionKind.DRAG_TO for s in steps)

    pom_path = tmp_path / "pages" / "KanbanPage.ts"
    spec_path = tmp_path / "tests" / "kanban.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert ".dragTo(this." in pom_text


def test_contenteditable_emits_press_sequentially_and_chained_iframe_emits_frame_locator(tmp_path: Path):
    """Verify contenteditable fill emits .pressSequentially and nested frame_chain emits chained .frameLocator."""
    trace = {
        "actions": [
            {
                "action": "fill",
                "target": {
                    "role": "textbox",
                    "name": "Rich Text Editor",
                    "contenteditable": True,
                    "frame_chain": [
                        {"title": "Outer Shell Frame"},
                        {"name": "innerEditorFrame"},
                    ],
                },
                "value": "Formatted release notes",
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="editor",
        class_name="EditorPage",
        test_title="Edit rich text inside nested frames",
        compact_trace=trace,
        base_url="https://example.com/editor",
    )
    steps = plan.methods[0].steps
    assert any(s.kind == ActionKind.PRESS_SEQUENTIALLY for s in steps)
    assert all(s.kind != ActionKind.FILL for s in steps)

    pom_path = tmp_path / "pages" / "EditorPage.ts"
    spec_path = tmp_path / "tests" / "editor.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")

    assert '.frameLocator("iframe[title=\\"Outer Shell Frame\\"]").frameLocator("iframe[name=\\"innerEditorFrame\\"]")' in pom_text
    assert '.pressSequentially("Formatted release notes");' in pom_text
    assert '.fill(' not in pom_text
