"""
tests/test_compiler_fixtures.py
================================
Offline regression fixture bank covering the 12 fail-loud compiler pipeline invariants:
1. Buttonless form with submit=True emitting .press("Enter")
2. Autocomplete input with slowly=True emitting .pressSequentially(...)
3. Keyboard navigation (press_key e.g. Escape / Tab)
4. Native <select> dropdown (select_option)
5. Checkbox/radio (check / uncheck)
6. Hover-revealed control (hover)
7. File upload (setInputFiles)
8. Page with <section class="main"> and no semantic <main> emitting landmark_role=None
9. Portaled Radix/MUI role="menu" without row nesting
10. Unmapped MCP action/flag raising IRCompilationError loudly
11. Duplicate locator and readback assertion deduplication
12. Public app on a shared domain ignoring a stale auth cache file from another path
"""

import pytest
from pathlib import Path

from schemas.test_plan_ir import (
    ActionKind,
    ActionStepIR,
    AssertionKind,
    ContainerScopeIR,
    IRCompilationError,
    MatchMode,
    ProvenanceTag,
)
from utils.ir_compiler import (
    compile_trace_to_test_plan_ir,
    emit_test_plan_to_files,
    parse_snapshot_nodes,
)
from utils.naming import (
    get_auth_cache_key,
    get_storage_state_file_name,
    get_auth_state_path,
)


def test_fixture_1_buttonless_form_submit_enter(tmp_path: Path):
    """1. Buttonless form with submit=True emits .press('Enter')."""
    trace = {
        "actions": [
            {
                "action": "type",
                "target": {"role": "textbox", "name": "What needs to be done?"},
                "text": "Clean room",
                "submit": True,
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="todo",
        class_name="TodoPage",
        test_title="Add item via Enter",
        compact_trace=trace,
        base_url="https://example.com/todo",
    )
    assert len(plan.methods) == 1
    steps = plan.methods[0].steps
    assert len(steps) == 2
    assert steps[0].kind == ActionKind.FILL
    assert steps[0].default_test_value == "Clean room"
    assert steps[1].kind == ActionKind.PRESS
    assert steps[1].key_name == "Enter"

    pom_path = tmp_path / "pages" / "TodoPage.ts"
    spec_path = tmp_path / "tests" / "todo.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert '.fill("Clean room");' in pom_text
    assert '.press("Enter");' in pom_text


def test_fixture_2_autocomplete_slowly_press_sequentially(tmp_path: Path):
    """2. Autocomplete input with slowly=True emits .pressSequentially(...)."""
    trace = {
        "actions": [
            {
                "action": "type",
                "target": {"role": "combobox", "name": "Search Destinations"},
                "text": "San Francisco",
                "slowly": True,
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="search",
        class_name="SearchPage",
        test_title="Search destination with autocomplete",
        compact_trace=trace,
        base_url="https://example.com/search",
    )
    steps = plan.methods[0].steps
    assert len(steps) == 1
    assert steps[0].kind == ActionKind.PRESS_SEQUENTIALLY
    assert steps[0].default_test_value == "San Francisco"

    pom_path = tmp_path / "pages" / "SearchPage.ts"
    spec_path = tmp_path / "tests" / "search.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert '.pressSequentially("San Francisco");' in pom_text


def test_fixture_3_keyboard_navigation_press_key(tmp_path: Path):
    """3. Keyboard navigation (press_key e.g. Escape / Tab) emits .press(key)."""
    trace = {
        "actions": [
            {
                "action": "press_key",
                "target": {"role": "dialog", "name": "Modal Window"},
                "key": "Escape",
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="modal",
        class_name="ModalPage",
        test_title="Dismiss modal via Escape",
        compact_trace=trace,
        base_url="https://example.com/modal",
    )
    steps = plan.methods[0].steps
    assert len(steps) == 1
    assert steps[0].kind == ActionKind.PRESS
    assert steps[0].key_name == "Escape"

    pom_path = tmp_path / "pages" / "ModalPage.ts"
    spec_path = tmp_path / "tests" / "modal.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert '.press("Escape");' in pom_text


def test_fixture_4_native_select_dropdown(tmp_path: Path):
    """4. Native <select> dropdown (select_option) emits .selectOption(...)."""
    trace = {
        "actions": [
            {
                "action": "select_option",
                "target": {"role": "combobox", "name": "Country"},
                "option_value": "CA",
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="profile",
        class_name="ProfilePage",
        test_title="Select Country",
        compact_trace=trace,
        base_url="https://example.com/profile",
    )
    steps = plan.methods[0].steps
    assert len(steps) == 1
    assert steps[0].kind == ActionKind.SELECT_OPTION
    assert steps[0].default_test_value == "CA"

    pom_path = tmp_path / "pages" / "ProfilePage.ts"
    spec_path = tmp_path / "tests" / "profile.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert '.selectOption("CA");' in pom_text


def test_fixture_5_checkbox_check_uncheck(tmp_path: Path):
    """5. Checkbox/radio (check / uncheck) emits .check() and .uncheck()."""
    trace = {
        "actions": [
            {
                "action": "check",
                "target": {"role": "checkbox", "name": "Terms and Conditions"},
            },
            {
                "action": "uncheck",
                "target": {"role": "checkbox", "name": "Marketing Emails"},
            },
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="signup",
        class_name="SignupPage",
        test_title="Manage preferences",
        compact_trace=trace,
        base_url="https://example.com/signup",
    )
    steps = plan.methods[0].steps
    assert len(steps) == 2
    assert steps[0].kind == ActionKind.CHECK
    assert steps[1].kind == ActionKind.UNCHECK

    pom_path = tmp_path / "pages" / "SignupPage.ts"
    spec_path = tmp_path / "tests" / "signup.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert '.check();' in pom_text
    assert '.uncheck();' in pom_text


def test_fixture_6_hover_revealed_control(tmp_path: Path):
    """6. Hover-revealed control (hover) emits .hover()."""
    trace = {
        "actions": [
            {
                "action": "hover",
                "target": {"role": "button", "name": "Account Menu"},
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="nav",
        class_name="NavPage",
        test_title="Hover account menu",
        compact_trace=trace,
        base_url="https://example.com/nav",
    )
    steps = plan.methods[0].steps
    assert len(steps) == 1
    assert steps[0].kind == ActionKind.HOVER

    pom_path = tmp_path / "pages" / "NavPage.ts"
    spec_path = tmp_path / "tests" / "nav.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert '.hover();' in pom_text


def test_fixture_7_file_upload_set_input_files(tmp_path: Path):
    """7. File upload (file_upload) emits .setInputFiles(...)."""
    trace = {
        "actions": [
            {
                "action": "file_upload",
                "target": {"role": "button", "name": "Upload Document"},
                "files": ["fixtures/spec.pdf"],
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="docs",
        class_name="DocsPage",
        test_title="Upload file",
        compact_trace=trace,
        base_url="https://example.com/docs",
    )
    steps = plan.methods[0].steps
    assert len(steps) == 1
    assert steps[0].kind == ActionKind.SET_INPUT_FILES
    assert steps[0].files == ["fixtures/spec.pdf"]

    pom_path = tmp_path / "pages" / "DocsPage.ts"
    spec_path = tmp_path / "tests" / "docs.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert '.setInputFiles(["fixtures/spec.pdf"]);' in pom_text


def test_fixture_8_section_main_no_semantic_main(tmp_path: Path):
    """8. Page with <section class='main'> and no semantic <main> emits landmark_role=None."""
    snap = """- heading "todos" [level=1]
- textbox "What needs to be done?"
- list:
  - listitem:
    - text: Verify headless CRUD
"""
    nodes = parse_snapshot_nodes(snap)
    for n in nodes:
        assert n.get("landmark_role") is None, f"Node {n} falsely claimed landmark_role"

    trace = {
        "actions": [
            {
                "action": "type",
                "target": {"role": "textbox", "name": "What needs to be done?"},
                "text": "Verify headless CRUD",
                "submit": True,
            }
        ],
        "initial_snapshot": snap,
        "snapshots": [snap],
    }
    outcomes = [
        {"outcome_id": "O1", "requested": "Confirm 'Verify headless CRUD' shows up in the list"}
    ]
    plan = compile_trace_to_test_plan_ir(
        module_name="todo",
        class_name="TodoPage",
        test_title="Verify item on non-main app",
        compact_trace=trace,
        workflow_outcomes=outcomes,
        base_url="https://marmelab.com/react-admin-todo",
    )
    # The assertion locator for "Verify headless CRUD" must NOT be scoped inside getByRole("main")
    for loc in plan.locators:
        if loc.value == "Verify headless CRUD":
            assert loc.container is None, "Unexpected container on page without <main>"

    pom_path = tmp_path / "pages" / "TodoPage.ts"
    spec_path = tmp_path / "tests" / "todo.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert 'getByRole("main")' not in pom_text


def test_fixture_9_portaled_radix_mui_menu(tmp_path: Path):
    """9. Portaled Radix/MUI role='menu' scopes without table row nesting."""
    trace = {
        "actions": [
            {
                "action": "click",
                "target": {
                    "role": "menuitem",
                    "name": "Delete",
                    "snapshot_role_records": [("menuitem", "Delete", "menu", "")],
                },
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="menu",
        class_name="MenuPage",
        test_title="Click delete menu item",
        compact_trace=trace,
        base_url="https://example.com/menu",
    )
    menu_loc = next(l for l in plan.locators if l.value == "Delete")
    assert menu_loc.container is not None
    assert menu_loc.container.role == "menu"
    assert menu_loc.container.match_mode == MatchMode.NONE

    pom_path = tmp_path / "pages" / "MenuPage.ts"
    spec_path = tmp_path / "tests" / "menu.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert 'this.root.getByRole("menu").getByRole("menuitem", { name: "Delete", exact: true })' in pom_text


def test_fixture_10_unmapped_action_or_flag_raises_ir_compilation_error():
    """10. Unmapped MCP action or unexpected non-empty flag raises IRCompilationError loudly."""
    # Unknown action type
    bad_action_trace = {
        "actions": [
            {
                "action": "unsupported_voice_command",
                "target": {"role": "button", "name": "Speak"},
            }
        ]
    }
    with pytest.raises(IRCompilationError) as exc_action:
        compile_trace_to_test_plan_ir(
            module_name="voice",
            class_name="VoicePage",
            test_title="Voice test",
            compact_trace=bad_action_trace,
        )
    assert "Unmapped MCP action type: 'unsupported_voice_command'" in str(exc_action.value)

    # Unknown non-empty action flag
    bad_flag_trace = {
        "actions": [
            {
                "action": "click",
                "target": {"role": "button", "name": "Speak"},
                "unknown_experimental_flag": True,
            }
        ]
    }
    with pytest.raises(IRCompilationError) as exc_flag:
        compile_trace_to_test_plan_ir(
            module_name="voice",
            class_name="VoicePage",
            test_title="Voice test",
            compact_trace=bad_flag_trace,
        )
    assert "Unmapped action flag(s)" in str(exc_flag.value)
    assert "unknown_experimental_flag" in str(exc_flag.value)


def test_fixture_11_duplicate_locator_and_readback_deduplication(tmp_path: Path):
    """11. Duplicate Page Object locators and redundant readback assertions are deduplicated."""
    trace = {
        "actions": [
            {
                "action": "type",
                "target": {"role": "textbox", "name": "Message"},
                "text": "Hello World",
            },
            {
                "action": "type",
                "target": {"role": "textbox", "name": "Message"},
                "text": "Updated Text",
            },
        ],
        "initial_snapshot": '- textbox "Message"\n',
        "snapshots": ['- textbox "Message"\n- text: Hello World\n'],
    }
    outcomes = [
        {"outcome_id": "O1", "requested": "Verify 'Hello World' message is displayed"}
    ]
    plan = compile_trace_to_test_plan_ir(
        module_name="chat",
        class_name="ChatPage",
        test_title="Verify chat message",
        compact_trace=trace,
        workflow_outcomes=outcomes,
        base_url="https://example.com/chat",
    )
    # 1. Locator deduplication: Only ONE locator for the 'Message' textbox
    textbox_locators = [l for l in plan.locators if l.role == "textbox" and l.value == "Message"]
    assert len(textbox_locators) == 1, f"Expected 1 textbox locator, found: {textbox_locators}"

    # 2. Readback deduplication: O1 (EXPLICIT_INTENT) verified 'Hello World'.
    # Any redundant OBSERVED_OUTCOME readback verifying 'Hello World' must be suppressed.
    hello_assertions = [
        c.assertion for c in plan.spec_flow
        if c.assertion and (c.assertion.expected_value == "Hello World" or
                           (c.assertion.target_property and "hello" in c.assertion.target_property.lower()))
    ]
    assert len(hello_assertions) == 1
    assert hello_assertions[0].provenance == ProvenanceTag.EXPLICIT_INTENT


def test_fixture_12_auth_cache_isolation_by_hostname_and_path():
    """12. Public app on shared domain isolates auth storage state filename by hostname + path digest."""
    url_todo = "https://marmelab.com/react-admin-todo"
    url_helpdesk = "https://marmelab.com/react-admin-helpdesk"
    url_root = "https://marmelab.com"

    key_todo = get_auth_cache_key(url_todo)
    key_helpdesk = get_auth_cache_key(url_helpdesk)
    key_root = get_auth_cache_key(url_root)

    # All three must have different keys
    assert key_todo != key_helpdesk
    assert key_todo != key_root
    assert key_helpdesk != key_root

    # The file names must be distinct
    file_todo = get_storage_state_file_name(url_todo)
    file_helpdesk = get_storage_state_file_name(url_helpdesk)
    assert file_todo != file_helpdesk
    assert file_todo.startswith("marmelab_com_")
    assert file_helpdesk.startswith("marmelab_com_")

    # Stale cache path resolution for todo must not resolve to helpdesk
    path_todo = get_auth_state_path(url_todo)
    assert "react-admin-helpdesk" not in path_todo.name
    assert path_todo.name == file_todo


def test_fixture_13_trace_metadata_keys_pass_without_fallback():
    """13. TRACE_METADATA_KEYS (delta fields) pass compilation without triggering fallback."""
    trace = {
        "actions": [
            {
                "sequence": 0,
                "action": {
                    "action": "click",
                    "intent_quote": "Click search button",
                    "rendered_control_delta": [{"role": "button", "name": "Search"}],
                    "rendered_text_delta": ["Results updated"],
                    "semantic_delta": {"added": ["row1"]},
                },
                "target": {"role": "button", "name": "Search"},
                "rendered_control_delta": [{"role": "button", "name": "Search"}],
                "rendered_text_delta": ["Results updated"],
                "semantic_delta": {"added": ["row1"]},
                "settled_rendered_control_delta": [],
                "settled_semantic_delta": {},
                "before_url": "https://example.com",
                "after_url": "https://example.com/search",
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="search",
        class_name="SearchPage",
        test_title="Search test",
        compact_trace=trace,
        base_url="https://example.com",
    )
    assert len(plan.locators) == 1
    assert plan.locators[0].role == "button"
    assert plan.locators[0].value == "Search"


def test_fixture_14_dynamic_counter_normalization_regex(tmp_path: Path):
    """14. Dynamic counter normalization matches 241, 60, (60), 1,241, and rejects South Asia Pacific."""
    import re
    from utils.ir_compiler import build_bounded_counter_regex, strip_counter_badge

    trace = {
        "user_intent": 'Check the "South Asia" checkbox under HQ Region',
        "actions": [
            {
                "sequence": 0,
                "action": {
                    "action": "click",
                    "intent_quote": 'Check the "South Asia" checkbox under HQ Region',
                },
                "target": {"role": "checkbox", "name": "South Asia241"},
                "before_snapshot": '- checkbox "South Asia241"',
                "after_snapshot": '- checkbox "South Asia60"',
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="companies",
        class_name="CompaniesPage",
        test_title='Check the "South Asia" checkbox under HQ Region',
        compact_trace=trace,
        base_url="https://www.ycombinator.com/companies",
    )
    loc = plan.locators[0]
    assert loc.role == "checkbox"
    assert loc.match_mode == MatchMode.ANCHORED_BADGE_REGEX
    assert loc.value == "South Asia"

    # Emit and test the regex directly against all variants
    pom_file = tmp_path / "CompaniesPage.ts"
    spec_file = tmp_path / "companies.spec.ts"
    emit_test_plan_to_files(plan, str(pom_file), str(spec_file))
    pom_content = pom_file.read_text(encoding="utf-8")

    # Verify regex pattern in POM
    assert "South Asia" in pom_content
    assert "/^South Asia" in pom_content or "/^South\\ Asia" in pom_content

    # Validate regex matching behavior
    counter_pattern = build_bounded_counter_regex("South Asia")
    regex = re.compile(counter_pattern, re.IGNORECASE)
    assert regex.match("South Asia241")
    assert regex.match("South Asia60")
    assert regex.match("South Asia 60")
    assert regex.match("South Asia (60)")
    assert regex.match("South Asia 1,241")
    assert not regex.match("South Asia Pacific")


def test_fixture_15_legitimate_numbered_labels_preserved_exact(tmp_path: Path):
    """15. Legitimate numbered labels (Windows 11, ISO 27001) stay exact when not dynamic counters."""
    trace = {
        "user_intent": 'Select Windows 11 operating system',
        "actions": [
            {
                "sequence": 0,
                "action": {
                    "action": "click",
                    "intent_quote": 'Select Windows 11 operating system',
                },
                "target": {"role": "checkbox", "name": "Windows 11"},
                "before_snapshot": '- checkbox "Windows 11"',
                "after_snapshot": '- checkbox "Windows 11" [checked]',
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="os",
        class_name="OsPage",
        test_title='Select Windows 11 operating system',
        compact_trace=trace,
        base_url="https://example.com/os",
    )
    loc = plan.locators[0]
    assert loc.role == "checkbox"
    assert loc.match_mode == MatchMode.EXACT
    assert loc.value == "Windows 11"

    pom_file = tmp_path / "OsPage.ts"
    spec_file = tmp_path / "os.spec.ts"
    emit_test_plan_to_files(plan, str(pom_file), str(spec_file))
    pom_content = pom_file.read_text(encoding="utf-8")
    assert '{ name: "Windows 11", exact: true }' in pom_content


def test_fixture_16_handle_dialog_hoisted_before_click(tmp_path: Path):
    """16. HANDLE_DIALOG is hoisted before its triggering click action."""
    trace = {
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {"role": "button", "name": "Delete Account"},
            },
            {
                "sequence": 1,
                "action": "handle_dialog",
                "dialog_action": "accept",
                "target": {"role": "button", "name": "Delete Account"},
            }
        ]
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="account",
        class_name="AccountPage",
        test_title="Delete Account with confirmation dialog",
        compact_trace=trace,
        base_url="https://example.com/account",
    )
    workflow_steps = plan.methods[0].steps
    assert len(workflow_steps) == 2
    # HANDLE_DIALOG must appear at index 0 (before the click at index 1)
    assert workflow_steps[0].kind == ActionKind.HANDLE_DIALOG
    assert workflow_steps[1].kind == ActionKind.CLICK

    pom_file = tmp_path / "AccountPage.ts"
    spec_file = tmp_path / "account.spec.ts"
    emit_test_plan_to_files(plan, str(pom_file), str(spec_file))
    pom_content = pom_file.read_text(encoding="utf-8")
    dialog_pos = pom_content.find("this.page.once('dialog'") if "this.page.once('dialog'" in pom_content else pom_content.find('this.page.once("dialog"')
    click_pos = pom_content.find('.click()')
    assert dialog_pos != -1
    assert click_pos != -1
    assert dialog_pos < click_pos, "Expected dialog listener to be registered BEFORE click()"


# ==== Slice 2 TDD tests ====

def test_rejects_vacuous_self_assertion_and_static_nav_link(tmp_path: Path):
    """Assert that vacuous self-assertions and static <nav> link assertions are rejected."""
    # Case 1: Explicit assertions targeting the clicked button and static navigation
    trace = {
        "actions": [
            {"action": "click", "target": {"role": "button", "name": "Submit"}},
        ],
        "assertions": [
            {"target": {"role": "button", "name": "Submit"}, "assertion": "visible"},
            {"target": {"role": "navigation", "name": "Main Nav"}, "assertion": "visible"},
        ],
    }
    with pytest.raises(IRCompilationError):
        compile_trace_to_test_plan_ir(
            module_name="vacuous",
            class_name="VacuousPage",
            test_title="Vacuous assertion",
            compact_trace=trace,
            base_url="https://example.com/vacuous",
        )

    # Case 2: Workflow outcomes must never fall back to clicked button or static <nav> link
    nav_trace = {
        "actions": [
            {
                "action": "click",
                "target": {"role": "button", "name": "Save Draft"},
                "before_snapshot": '- navigation "Header":\n  - link "Pricing"\n- main:\n  - button "Save Draft"\n',
                "after_snapshot": '- navigation "Header":\n  - link "Pricing"\n- main:\n  - button "Save Draft"\n  - text: Draft saved\n',
            }
        ],
        "snapshots": [
            '- navigation "Header":\n  - link "Pricing"\n- main:\n  - button "Save Draft"\n  - text: Draft saved\n',
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="editor",
        class_name="EditorPage",
        test_title="Save draft verifies confirmation",
        compact_trace=nav_trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Click Save Draft and verify Pricing or Draft saved"}],
        base_url="https://example.com/editor",
    )
    pom_path = tmp_path / "pages" / "EditorPage.ts"
    spec_path = tmp_path / "tests" / "editor.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    spec_text = spec_path.read_text(encoding="utf-8")
    assert "saveDraftButton).toBeVisible()" not in spec_text
    assert "pricingLink).toBeVisible()" not in spec_text
    assert "draftSavedText" in spec_text


def test_dynamic_counter_emits_not_to_have_text(tmp_path: Path):
    """Dynamic counter change should emit a not.toHaveText assertion on the counter, never toBeVisible on the button."""
    trace = {
        "actions": [{"action": "click", "target": {"role": "button", "name": "Increment"}}],
        "snapshots": {
            "before": {"counter": {"text": "0"}},
            "after": {"counter": {"text": "1"}},
        },
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="counter",
        class_name="CounterPage",
        test_title="Counter increments",
        compact_trace=trace,
        base_url="https://example.com/counter",
    )
    pom_path = tmp_path / "pages" / "CounterPage.ts"
    spec_path = tmp_path / "tests" / "counter.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    spec_text = spec_path.read_text(encoding="utf-8")
    assert "not.toHaveText('0')" in spec_text or 'not.toHaveText("0")' in spec_text
    assert "incrementButton).toBeVisible()" not in spec_text

    # Also verify YAML ARIA snapshot counter delta without structured dict
    yaml_trace = {
        "actions": [
            {
                "action": "click",
                "target": {"role": "button", "name": "Add Item"},
                "before_snapshot": '- main:\n  - text: Items: 0\n  - button "Add Item"\n',
                "after_snapshot": '- main:\n  - text: Items: 1\n  - button "Add Item"\n',
            }
        ],
        "initial_snapshot": '- main:\n  - text: Items: 0\n  - button "Add Item"\n',
        "snapshots": ['- main:\n  - text: Items: 1\n  - button "Add Item"\n'],
    }
    yaml_plan = compile_trace_to_test_plan_ir(
        module_name="cart",
        class_name="CartPage",
        test_title="Add item updates counter",
        compact_trace=yaml_trace,
        base_url="https://example.com/cart",
    )
    yaml_pom = tmp_path / "pages" / "CartPage.ts"
    yaml_spec = tmp_path / "tests" / "cart.spec.ts"
    emit_test_plan_to_files(yaml_plan, str(yaml_pom), str(yaml_spec))
    yaml_spec_text = yaml_spec.read_text(encoding="utf-8")
    assert 'not.toHaveText("Items: 0")' in yaml_spec_text or "not.toHaveText('Items: 0')" in yaml_spec_text
    assert "addItemButton).toBeVisible()" not in yaml_spec_text


def test_closing_dialog_emits_not_to_be_visible(tmp_path: Path):
    """Closing a dialog should emit not.toBeVisible assertion on the dialog locator."""
    trace = {
        "actions": [
            {"action": "click", "target": {"role": "button", "name": "Open Dialog"}},
            {"action": "click", "target": {"role": "button", "name": "Close"}},
        ],
        "assertions": [
            {"target": {"role": "dialog", "name": "Info"}, "assertion": "not_visible"}
        ],
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="dialog",
        class_name="DialogPage",
        test_title="Close dialog",
        compact_trace=trace,
        base_url="https://example.com/dialog",
    )
    pom_path = tmp_path / "pages" / "DialogPage.ts"
    spec_path = tmp_path / "tests" / "dialog.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    spec_text = spec_path.read_text(encoding="utf-8")
    assert "not.toBeVisible()" in spec_text
    assert "closeButton).toBeVisible()" not in spec_text

    # Also verify YAML before/after disappearing dialog via workflow_outcomes
    yaml_dialog_trace = {
        "actions": [
            {
                "action": "click",
                "target": {"role": "button", "name": "Close", "landmark": {"role": "dialog", "name": "Settings"}},
                "before_snapshot": '- dialog "Settings":\n  - button "Close"\n',
                "after_snapshot": '- main:\n  - button "Open Settings"\n',
            }
        ],
        "initial_snapshot": '- dialog "Settings":\n  - button "Close"\n',
        "snapshots": ['- main:\n  - button "Open Settings"\n'],
    }
    plan2 = compile_trace_to_test_plan_ir(
        module_name="settings",
        class_name="SettingsPage",
        test_title="Dismiss settings modal",
        compact_trace=yaml_dialog_trace,
        workflow_outcomes=[{"outcome_id": "O1", "requested": "Click Close and verify Settings dialog closes"}],
        base_url="https://example.com/settings",
    )
    pom2 = tmp_path / "pages" / "SettingsPage.ts"
    spec2 = tmp_path / "tests" / "settings.spec.ts"
    emit_test_plan_to_files(plan2, str(pom2), str(spec2))
    spec2_text = spec2.read_text(encoding="utf-8")
    assert "not.toBeVisible()" in spec2_text
    assert "closeButton).toBeVisible()" not in spec2_text


def test_calendar_gridcell_scoped_to_dialog_or_grid(tmp_path: Path):
    """Calendar gridcell clicks must be scoped to the active dialog or grid container in the POM."""
    import re
    trace = {
        "actions": [{"action": "click", "target": {"role": "gridcell", "name": "15"}}],
        "context": {"active_dialog": "DatePicker", "grid_container": "CalendarGrid"},
    }
    plan = compile_trace_to_test_plan_ir(
        module_name="calendar",
        class_name="CalendarPage",
        test_title="Select date",
        compact_trace=trace,
        base_url="https://example.com/calendar",
    )
    pom_path = tmp_path / "pages" / "CalendarPage.ts"
    spec_path = tmp_path / "tests" / "calendar.spec.ts"
    emit_test_plan_to_files(plan, str(pom_path), str(spec_path))
    pom_text = pom_path.read_text(encoding="utf-8")
    assert re.search(
        r'\.getByRole\(["\']dialog["\'],\s*\{\s*name:\s*["\']DatePicker["\'](?:,\s*exact:\s*true)?\s*\}\)\.getByRole\(["\']gridcell["\']',
        pom_text,
    ) or re.search(
        r'\.getByRole\(["\']grid["\'],\s*\{\s*name:\s*["\']CalendarGrid["\'](?:,\s*exact:\s*true)?\s*\}\)\.getByRole\(["\']gridcell["\']',
        pom_text,
    )


def test_auditor_surfaces_real_playwright_error_and_divergence_no_attr_error(tmp_path: Path, monkeypatch):
    """_check_compiler_trace_divergence must never raise AttributeError on TestExecutionResultsModel."""
    import json
    import main_v5
    from schemas import TestExecutionResultsModel

    handoffs_dir = tmp_path / "handoffs"
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    trace_file = handoffs_dir / "audit_mod_workflow_trace.json"
    trace_file.write_text(
        json.dumps({"actions": [{"action": "click", "target": {"role": "button", "name": "Delete"}}]}),
        encoding="utf-8",
    )

    orch = main_v5.PipelineOrchestratorV5.__new__(main_v5.PipelineOrchestratorV5)
    orch.run_artifacts = tmp_path

    captured_logs: list[tuple[str, dict]] = []

    def _fake_error(event: str, **kwargs):
        captured_logs.append((event, kwargs))

    monkeypatch.setattr(main_v5.log, "error", _fake_error)

    # TestExecutionResultsModel has runner_error, NOT error_log
    result = TestExecutionResultsModel(
        run_id="0" * 32,
        passed=False,
        runner_error="TimeoutError: locator.click: Timeout 30000ms exceeded",
    )
    assert not hasattr(result, "error_log")

    orch._check_compiler_trace_divergence("core", "audit_mod", contract=None, result=result)

    assert len(captured_logs) == 1
    event, fields = captured_logs[0]
    assert event == "COMPILER_TRACE_DIVERGENCE"
    assert "Timeout 30000ms exceeded" in fields["reason"]

