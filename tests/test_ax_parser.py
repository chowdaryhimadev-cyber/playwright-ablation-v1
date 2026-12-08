"""Unit tests for AXTreeParser checked-state propagation and LosslessPerception state diffs."""
from __future__ import annotations

from agents.explorer_v2.perception import LosslessPerception, compact_delta_summary, diff_control_states
from agents.flow_explorer import AXTreeParser


def _flatten(nodes):
    out = []
    for n in nodes:
        out.append(n)
        out.extend(_flatten(n.children))
    return out


def test_initially_unchecked_checkbox():
    snap = """Page URL: https://example.com/form
- main:
  - checkbox "Accept Terms" [ref=e1]
  - checkbox "Subscribe" [checked=false] [ref=e2]
"""
    nodes = _flatten(AXTreeParser().parse(snap))
    cbs = {n.name: n for n in nodes if n.role == "checkbox"}
    assert cbs["Accept Terms"].checked is False
    assert cbs["Subscribe"].checked is False

    controls = LosslessPerception(None, "https://example.com").parse_controls(snap, "https://example.com/form")
    by_name = {c["name"]: c for c in controls}
    assert by_name["Accept Terms"]["checked"] is False
    assert by_name["Subscribe"]["checked"] is False


def test_initially_checked_checkbox():
    snap = """Page URL: https://example.com/form
- main:
  - checkbox "Remember Me" [checked] [ref=e1]
  - checkbox "Auto Sync" [checked=true] [ref=e2]
  - switch "Dark Mode" [checked="true"] [ref=e3]
"""
    nodes = _flatten(AXTreeParser().parse(snap))
    by_name = {n.name: n for n in nodes if n.role in ("checkbox", "switch")}
    assert by_name["Remember Me"].checked is True
    assert by_name["Auto Sync"].checked is True
    assert by_name["Dark Mode"].checked is True

    controls = LosslessPerception(None, "https://example.com").parse_controls(snap, "https://example.com/form")
    ctrl_by_name = {c["name"]: c for c in controls}
    assert ctrl_by_name["Remember Me"]["checked"] is True
    assert ctrl_by_name["Auto Sync"]["checked"] is True
    assert ctrl_by_name["Dark Mode"]["checked"] is True


def test_checkbox_after_interaction_unchecked_to_checked():
    snap_before = """Page URL: https://example.com/tasks
- main:
  - checkbox "Mark Complete" [ref=e10]
"""
    snap_after = """Page URL: https://example.com/tasks
- main:
  - checkbox "Mark Complete" [checked] [ref=e10]
"""
    before_ctrls = LosslessPerception(None, "https://example.com").parse_controls(snap_before, "https://example.com/tasks")
    after_ctrls = LosslessPerception(None, "https://example.com").parse_controls(snap_after, "https://example.com/tasks")
    assert before_ctrls[0]["checked"] is False
    assert after_ctrls[0]["checked"] is True


def test_checkbox_inside_listitem_preserves_container_anchor_text():
    snap_before = """Page URL: https://example.com/items
- list:
  - listitem:
    - checkbox "Select item" [ref=e11]
    - text: Quarterly Report
"""
    snap_after = """Page URL: https://example.com/items
- list:
  - listitem:
    - checkbox "Select item" [checked] [ref=e11]
    - text: Quarterly Report
"""
    before_ctrls = LosslessPerception(None, "https://example.com").parse_controls(snap_before, "https://example.com/items")
    after_ctrls = LosslessPerception(None, "https://example.com").parse_controls(snap_after, "https://example.com/items")

    assert before_ctrls[0]["checked"] is False
    assert before_ctrls[0]["container_anchor_text"] == "Quarterly Report"
    assert after_ctrls[0]["checked"] is True
    assert after_ctrls[0]["container_anchor_text"] == "Quarterly Report"


def test_radio_button_checked_and_unchecked_state():
    snap = """Page URL: https://example.com/shipping
- radiogroup "Delivery Speed":
  - radio "Standard" [checked] [ref=e20]
  - radio "Express" [ref=e21]
  - radio "Overnight" [checked=false] [ref=e22]
"""
    nodes = _flatten(AXTreeParser().parse(snap))
    radios = {n.name: n for n in nodes if n.role == "radio"}
    assert radios["Standard"].checked is True
    assert radios["Express"].checked is False
    assert radios["Overnight"].checked is False

    controls = LosslessPerception(None, "https://example.com").parse_controls(snap, "https://example.com/shipping")
    by_name = {c["name"]: c for c in controls}
    assert by_name["Standard"]["checked"] is True
    assert by_name["Express"]["checked"] is False
    assert by_name["Overnight"]["checked"] is False


def test_state_transition_diff_across_consecutive_snapshots():
    snap1 = """Page URL: https://example.com/items
- list:
  - listitem:
    - checkbox "Toggle Item" [ref=e5]
    - text: Draft Proposal
"""
    snap2 = """Page URL: https://example.com/items
- list:
  - listitem:
    - checkbox "Toggle Item" [checked] [ref=e5]
    - text: Draft Proposal
"""
    c1 = LosslessPerception(None, "https://example.com").parse_controls(snap1, "https://example.com/items")
    c2 = LosslessPerception(None, "https://example.com").parse_controls(snap2, "https://example.com/items")

    diffs = diff_control_states(c1, c2)
    assert len(diffs) == 1
    assert diffs[0]["role"] == "checkbox"
    assert diffs[0]["name"] == "Toggle Item"
    assert diffs[0]["container_anchor_text"] == "Draft Proposal"
    assert diffs[0]["attribute"] == "checked"
    assert diffs[0]["before"] is False
    assert diffs[0]["after"] is True

    summary = compact_delta_summary(
        "https://example.com/items",
        "https://example.com/items",
        snap1,
        snap2,
        before_controls=c1,
        after_controls=c2,
    )
    assert "Control state changed:" in summary
    assert "checked False -> True" in summary
