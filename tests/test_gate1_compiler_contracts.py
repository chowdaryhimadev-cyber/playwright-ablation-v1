"""Gate 1 offline compiler contract tests (universal browser/DOM invariants, zero site hacks)."""
from __future__ import annotations

from pathlib import Path

from schemas.test_plan_ir import (
    ALLOWED_TRACE_KEYS,
    AssertionKind,
    MatchMode,
    TRACE_METADATA_KEYS,
)
from utils.ir_compiler import (
    build_locator_chain_ir,
    compile_trace_to_test_plan_ir,
    emit_test_plan_to_files,
)
from utils.locator_parser import parse_captured_locator


def test_observed_role_preserved_on_label_and_placeholder_locators():
    """LocatorChainIR keeps getByLabel codegen intact while preserving semantic_role."""
    loc = parse_captured_locator(
        'getByRole("listitem").filter({ hasText: "Buy milk" }).getByLabel("Toggle Todo")',
        "toggleTodoCheckbox",
        observed_role="checkbox",
    )
    assert loc is not None
    assert loc.role is None
    assert loc.match_mode == MatchMode.LABEL_EXACT
    assert loc.observed_role == "checkbox"
    assert loc.semantic_role == "checkbox"
    assert loc.container is not None
    assert loc.container.role == "listitem"
    assert loc.container.has_text == "Buy milk"

    loc2 = build_locator_chain_ir(
        "emailInput",
        {
            "role": "textbox",
            "name": "",
            "placeholder": "Work email",
        },
        [],
    )
    assert loc2.match_mode == MatchMode.PLACEHOLDER_EXACT
    assert loc2.semantic_role == "textbox"


def test_duplicate_label_rows_never_cross_match_in_control_states():
    """Guardrail 1b: toggling Row 2 ('Invoice #102') binds strictly to Row 2, never Row 1 ('Invoice #101')."""
    s0 = (
        '- row "Invoice #101" [ref=r1]:\n'
        '  - checkbox "Select row" [checked] [ref=c1]\n'
        '- row "Invoice #102" [ref=r2]:\n'
        '  - checkbox "Select row" [ref=c2]\n'
    )
    s1 = (
        '- row "Invoice #101" [ref=r1]:\n'
        '  - checkbox "Select row" [checked] [ref=c1]\n'
        '- row "Invoice #102" [ref=r2]:\n'
        '  - checkbox "Select row" [checked] [ref=c2]\n'
    )
    before_cs = [
        {
            "key": "Select row",
            "role": "checkbox",
            "accessible_name": "Select row",
            "checked": True,
            "visible": True,
            "container_role": "row",
            "container_name": "Invoice #101",
            "role_index": 0,
        },
        {
            "key": "Select row_2",
            "role": "checkbox",
            "accessible_name": "Select row",
            "checked": False,
            "visible": True,
            "container_role": "row",
            "container_name": "Invoice #102",
            "role_index": 1,
        },
    ]
    after_cs = [
        before_cs[0],
        {**before_cs[1], "checked": True},
    ]
    trace = {
        "status": "observed",
        "entry_url": "https://app.example.test/invoices",
        "final_url": "https://app.example.test/invoices",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "hover",
                "target": {
                    "role": "checkbox",
                    "name": "Select row",
                    "container": {"role": "row", "anchor": "Invoice #101"},
                    "captured_locator": 'getByRole("row").filter({ hasText: "Invoice #101" }).getByLabel("Select row")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": s0,
                "after_snapshot": s0,
                "before_control_states": before_cs,
                "after_control_states": before_cs,
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {
                    "role": "checkbox",
                    "name": "Select row",
                    "container": {"role": "row", "anchor": "Invoice #102"},
                    "captured_locator": 'getByRole("row").filter({ hasText: "Invoice #102" }).getByLabel("Select row")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://app.example.test/invoices",
                "after_url": "https://app.example.test/invoices",
                "before_snapshot": s0,
                "after_snapshot": s1,
                "before_control_states": before_cs,
                "after_control_states": after_cs,
            },
        ],
    }

    ir = compile_trace_to_test_plan_ir(
        module_name="invoices",
        class_name="InvoicesPage",
        test_title="Select Invoice #102 without touching Invoice #101",
        compact_trace=trace,
        base_url="https://app.example.test/invoices",
    )
    loc_by_prop = {l.property_name: l for l in ir.locators}
    chk_asserts = [
        c.assertion for c in ir.spec_flow
        if c.assertion and c.assertion.kind == AssertionKind.TO_BE_CHECKED
    ]
    assert len(chk_asserts) == 1
    bound_loc = loc_by_prop[chk_asserts[0].target_property]
    assert bound_loc.semantic_role == "checkbox"
    assert bound_loc.container is not None
    assert bound_loc.container.has_text == "Invoice #102"


def test_no_false_positive_to_be_checked_when_control_states_show_no_delta():
    """Guardrail 1a: redundant snapshot-regex passes are gone, so another checked row cannot trigger a false TO_BE_CHECKED."""
    s = (
        '- row "Row A" [ref=r1]:\n'
        '  - checkbox "Archive" [checked] [ref=c1]\n'
        '- row "Row B" [ref=r2]:\n'
        '  - checkbox "Archive" [ref=c2]\n'
    )
    unchanged_cs = [
        {
            "key": "Archive",
            "role": "checkbox",
            "accessible_name": "Archive",
            "checked": True,
            "visible": True,
            "container_role": "row",
            "container_name": "Row A",
            "role_index": 0,
        },
        {
            "key": "Archive_2",
            "role": "checkbox",
            "accessible_name": "Archive",
            "checked": False,
            "visible": True,
            "container_role": "row",
            "container_name": "Row B",
            "role_index": 1,
        },
    ]
    trace = {
        "status": "observed",
        "entry_url": "https://app.example.test/rows",
        "final_url": "https://app.example.test/rows",
        "snapshots": {"initial": s, "final": s},
        "actions": [
            {
                "sequence": 0,
                "action": "click",
                "target": {
                    "role": "checkbox",
                    "name": "Archive",
                    "container": {"role": "row", "anchor": "Row B"},
                    "captured_locator": 'getByRole("row").filter({ hasText: "Row B" }).getByLabel("Archive")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://app.example.test/rows",
                "after_url": "https://app.example.test/rows",
                "before_snapshot": s,
                "after_snapshot": s,
                "before_control_states": unchanged_cs,
                "after_control_states": unchanged_cs,
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="rows",
        class_name="RowsPage",
        test_title="Click disabled/no-op checkbox in Row B",
        compact_trace=trace,
        base_url="https://app.example.test/rows",
    )
    chk_asserts = [
        c.assertion for c in ir.spec_flow
        if c.assertion and c.assertion.kind == AssertionKind.TO_BE_CHECKED
    ]
    assert chk_asserts == []


def test_opacity_zero_custom_checkbox_and_submit_clear_vs_persistent_input(tmp_path: Path):
    """Custom opacity:0 checkbox (visible=False) still emits TO_BE_CHECKED; submit-and-clear skips TO_HAVE_VALUE."""
    s0 = '- textbox "Quick add" [ref=e1]\n'
    s1 = (
        '- textbox "Quick add" [ref=e1]\n'
        '- listitem [ref=e2]:\n'
        '  - checkbox "Mark done" [ref=e3]\n'
        '  - text: Deploy billing service\n'
    )
    s2 = (
        '- textbox "Quick add" [ref=e1]\n'
        '- listitem [ref=e2]:\n'
        '  - checkbox "Mark done" [checked] [ref=e3]\n'
        '  - text: Deploy billing service\n'
    )
    cs_after_add = [
        {"key": "Quick add", "role": "textbox", "accessible_name": "Quick add", "dom_value": "", "visible": True, "container_role": "main", "container_name": "", "role_index": 0},
        {"key": "Mark done_2", "role": "checkbox", "accessible_name": "Mark done", "checked": False, "visible": False, "container_role": "listitem", "container_name": "", "role_index": 0},
    ]
    cs_after_toggle = [
        cs_after_add[0],
        {**cs_after_add[1], "checked": True},
    ]
    trace = {
        "status": "observed",
        "entry_url": "https://app.example.test/board",
        "final_url": "https://app.example.test/board",
        "snapshots": {"initial": s0, "final": s2},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "text": "Deploy billing service",
                "submit": True,
                "target": {"role": "textbox", "name": "Quick add"},
                "before_url": "https://app.example.test/board",
                "after_url": "https://app.example.test/board",
                "before_snapshot": s0,
                "after_snapshot": s1,
                "before_control_states": [cs_after_add[0]],
                "after_control_states": cs_after_add,
                "transient_mutations": [{"kind": "added", "text": "Deploy billing service"}],
            },
            {
                "sequence": 1,
                "action": "click",
                "target": {
                    "role": "checkbox",
                    "name": "Mark done",
                    "container_anchor_text": "Deploy billing service",
                    "container": {"role": "listitem", "anchor": "Deploy billing service"},
                    "captured_locator": 'getByRole("listitem").filter({ hasText: "Deploy billing service" }).getByLabel("Mark done")',
                    "captured_locator_count": 1,
                    "captured_locator_verified": True,
                },
                "before_url": "https://app.example.test/board",
                "after_url": "https://app.example.test/board",
                "before_snapshot": s1,
                "after_snapshot": s2,
                "before_control_states": cs_after_add,
                "after_control_states": cs_after_toggle,
            },
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="board",
        class_name="BoardPage",
        test_title="Add task and mark it done",
        compact_trace=trace,
        base_url="https://app.example.test/board",
    )
    assertions = [c.assertion for c in ir.spec_flow if c.assertion is not None]
    assert any(a.kind == AssertionKind.TO_BE_CHECKED and a.negated is False for a in assertions)
    assert not any(a.kind == AssertionKind.TO_HAVE_VALUE and a.expected_value == "Deploy billing service" for a in assertions)

    pom_path = tmp_path / "boardPage.ts"
    spec_path = tmp_path / "board.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert ".toBeChecked()" in spec_code
    assert ".toHaveValue('Deploy billing service')" not in spec_code


def test_persistent_form_input_keeps_to_have_value_and_canonical_trace_keys():
    """Persistent form input (not cleared) keeps TO_HAVE_VALUE; transient_mutations is in canonical schema."""
    assert "transient_mutations" in TRACE_METADATA_KEYS
    assert "transient_mutations" in ALLOWED_TRACE_KEYS

    s0 = '- textbox "Company Name" [ref=e1]\n'
    s1 = '- textbox "Company Name" [ref=e1]: Acme Corp\n'
    trace = {
        "status": "observed",
        "entry_url": "https://app.example.test/settings",
        "final_url": "https://app.example.test/settings",
        "snapshots": {"initial": s0, "final": s1},
        "actions": [
            {
                "sequence": 0,
                "action": "type",
                "text": "Acme Corp",
                "submit": False,
                "target": {"role": "textbox", "name": "Company Name"},
                "before_url": "https://app.example.test/settings",
                "after_url": "https://app.example.test/settings",
                "before_snapshot": s0,
                "after_snapshot": s1,
                "before_control_states": [
                    {"key": "Company Name", "role": "textbox", "accessible_name": "Company Name", "dom_value": "", "visible": True, "container_role": "form", "container_name": "", "role_index": 0}
                ],
                "after_control_states": [
                    {"key": "Company Name", "role": "textbox", "accessible_name": "Company Name", "dom_value": "Acme Corp", "visible": True, "container_role": "form", "container_name": "", "role_index": 0}
                ],
            }
        ],
    }
    ir = compile_trace_to_test_plan_ir(
        module_name="settings",
        class_name="SettingsPage",
        test_title="Edit company name",
        compact_trace=trace,
        base_url="https://app.example.test/settings",
    )
    assertions = [c.assertion for c in ir.spec_flow if c.assertion is not None]
    assert any(a.kind == AssertionKind.TO_HAVE_VALUE and a.expected_value == "Acme Corp" for a in assertions)
