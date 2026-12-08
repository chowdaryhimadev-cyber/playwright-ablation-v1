"""
utils/dom_pruner.py — High-Performance DOM & Accessibility Tree Pruner
Protocol: AGENTS.md Protocol v5 (Deterministic, Enterprise-Grade, Zero Static Data)
Inspired by: Browser-Use & Stagehand DOM compaction patterns.
"""

from typing import Dict, Any, List, Optional
import re

INTERACTIVE_ROLES = {
    "button", "link", "textbox", "searchbox", "checkbox", "radio",
    "combobox", "menuitem", "menuitemcheckbox", "menuitemradio",
    "tab", "switch", "option", "treeitem", "slider", "spinbutton"
}

def prune_ax_node(node_dict: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Recursively prunes an Accessibility Tree node dictionary, eliminating
    ephemeral IDs and non-interactive empty branches.
    """
    if not isinstance(node_dict, dict):
        return None

    role = (node_dict.get("role") or "").lower().strip()
    name = (node_dict.get("name") or "").strip()

    if re.match(r'^(?:e_\d+|node_\d+|f\d+e\d+|e\d+|ref=e?\d+)$', name, re.IGNORECASE):
        name = ""

    raw_children = node_dict.get("children", [])
    pruned_children: List[Dict[str, Any]] = []
    if isinstance(raw_children, list):
        for child in raw_children:
            pruned_child = prune_ax_node(child)
            if pruned_child:
                pruned_children.append(pruned_child)

    has_busy = bool(node_dict.get("aria-busy") or node_dict.get("attributes", {}).get("aria-busy"))
    has_meaningful_content = bool(name) or bool(node_dict.get("placeholder")) or has_busy
    is_interactive = role in INTERACTIVE_ROLES

    if not is_interactive and not has_meaningful_content and not pruned_children:
        return None

    compact_node: Dict[str, Any] = {
        "role": role,
    }
    if name:
        compact_node["name"] = name
    if node_dict.get("placeholder"):
        compact_node["placeholder"] = node_dict["placeholder"]
    if node_dict.get("data-testid"):
        compact_node["data-testid"] = node_dict["data-testid"]
    if node_dict.get("attributes", {}).get("aria-label"):
        compact_node["aria-label"] = node_dict["attributes"]["aria-label"]
    for attr in ("aria-busy", "aria-live", "aria-disabled", "aria-expanded"):
        val = node_dict.get("attributes", {}).get(attr) or node_dict.get(attr)
        if val is not None:
            compact_node[attr] = val
    if pruned_children:
        compact_node["children"] = pruned_children

    return compact_node

def compact_ax_snapshot_text(raw_snapshot: str, max_lines: int = 150) -> str:
    """
    Takes an accessibility tree text dump and strips noise, ephemeral IDs,
    and empty static layout containers while PRESERVING line indentation.
    """
    if not raw_snapshot or not isinstance(raw_snapshot, str):
        return ""

    compact_lines = []
    for line in raw_snapshot.splitlines():
        trimmed = line.strip()
        if not trimmed:
            continue
        # Drop pure structural wrappers with no accessible name
        if re.match(r'^[-\s]*(?:generic|none|presentation|section|region|group|paragraph|LayoutTable)\s*$', trimmed, re.IGNORECASE):
            continue
        cleaned_line = line
        if re.search(r'ref=e_?\d+', cleaned_line, re.IGNORECASE):
            cleaned_line = re.sub(r'\s*ref=[\'"]?e_?\d+[\'"]?', '', cleaned_line, flags=re.IGNORECASE)
        compact_lines.append(cleaned_line)

    return "\n".join(compact_lines[:max_lines])

def format_indexed_snapshot_text(raw_snapshot: str, max_items: int = 100) -> str:
    """
    Formats an accessibility snapshot into numbered indexed elements:
    [1] tab "Billing" [selected=false]
    [2] button "Download Receipt"
    """
    if not raw_snapshot or not isinstance(raw_snapshot, str):
        return ""

    indexed_lines = []
    seen = set()
    idx = 1

    for line in raw_snapshot.splitlines():
        trimmed = line.strip()
        trimmed = re.sub(r'^[-\*\+\s\d\.\:\[\]]+', '', trimmed).strip()
        trimmed = re.sub(r'\s*\[ref=[^\]]+\]', '', trimmed, flags=re.IGNORECASE)
        trimmed = re.sub(r'\s*ref=[\'"]?[^\s\'"]+[\'"]?', '', trimmed, flags=re.IGNORECASE)

        if not trimmed:
            continue
        if re.match(r'^(?:generic|none|presentation|section|region|group|paragraph|LayoutTable)\s*:?$', trimmed, re.IGNORECASE):
            continue

        if trimmed not in seen:
            seen.add(trimmed)
            indexed_lines.append(f"[{idx}] {trimmed}")
            idx += 1
            if idx > max_items:
                break

    return "\n".join(indexed_lines)

