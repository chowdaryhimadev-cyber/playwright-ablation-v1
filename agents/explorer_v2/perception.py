"""Lossless browser perception and MCP action execution adapter for FlowExplorerV2."""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from utils.ax_snapshot_engine import diff_snapshots


INTERACTIVE_ROLES = frozenset({
    "button",
    "link",
    "textbox",
    "searchbox",
    "spinbutton",
    "combobox",
    "checkbox",
    "radio",
    "switch",
    "tab",
    "menuitem",
    "option",
})


def build_semantic_target_identity(
    action: str,
    target: Optional[dict[str, Any]],
    *,
    text: str = "",
    option_value: str = "",
    key_name: str = "",
) -> tuple[str, str, str, str, str]:
    """Return a stable, ref-free semantic target identity for repeat-cycle detection.

    Format: (action_type, semantic_role, accessible_name, container_anchor_text, relevant_state_bucket)
    """
    tgt = target or {}
    targeted = action in ("click", "type", "select", "hover")
    role = str(tgt.get("role") or "").strip().lower() if targeted else ""
    name = str(tgt.get("name") or "").strip() if targeted else ""
    c_dict = tgt.get("container") if isinstance(tgt.get("container"), dict) else {}
    container_anchor = (
        str(tgt.get("container_anchor_text") or c_dict.get("anchor") or c_dict.get("name") or "").strip()
        if targeted
        else ""
    )
    if targeted and not container_anchor:
        try:
            obs_cnt = int(tgt.get("observed_count") or 1)
        except Exception:
            obs_cnt = 1
        if obs_cnt > 1 and tgt.get("observed_index") is not None:
            container_anchor = f"idx:{tgt.get('observed_index')}"

    if action in ("type", "select", "press_key", "wait"):
        state_bucket = text or option_value or key_name or ""
    elif targeted and role in ("checkbox", "radio", "switch") and tgt.get("checked") is not None:
        state_bucket = f"checked={tgt.get('checked')}"
    else:
        state_bucket = ""

    return (action, role, name, container_anchor, state_bucket)


def is_same_origin(url_a: str, url_b: str) -> bool:
    """Return True if two URLs share scheme and host (or if target is relative)."""
    a = urlparse((url_a or "").strip())
    b = urlparse((url_b or "").strip())
    if not a.netloc:
        return True
    return a.scheme.lower() == b.scheme.lower() and a.netloc.lower() == b.netloc.lower()


def extract_page_url(snapshot: str, fallback_url: str) -> str:
    """Extract the current Page URL header from a Playwright MCP snapshot."""
    match = re.search(r"Page URL:\s*(\S+)", snapshot or "")
    return match.group(1).strip() if match else fallback_url


def diff_control_states(
    before_controls: list[dict[str, Any]],
    after_controls: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute per-control state transitions (checked/disabled/expanded/selected) across two snapshots."""
    def _key(ctrl: dict[str, Any]) -> tuple[str, str, str, str]:
        return (
            str(ctrl.get("role") or ""),
            str(ctrl.get("name") or ""),
            str(ctrl.get("container_anchor_text") or ""),
            str(ctrl.get("observed_index") or "0"),
        )

    before_map = {_key(c): c for c in (before_controls or [])}
    transitions: list[dict[str, Any]] = []
    for ctrl in (after_controls or []):
        prev = before_map.get(_key(ctrl))
        if not prev:
            continue
        for attr in ("checked", "disabled", "expanded", "selected"):
            if prev.get(attr) != ctrl.get(attr):
                transitions.append({
                    "role": ctrl.get("role", ""),
                    "name": ctrl.get("name", ""),
                    "container_anchor_text": ctrl.get("container_anchor_text", ""),
                    "attribute": attr,
                    "before": prev.get(attr),
                    "after": ctrl.get(attr),
                })
    return transitions


def build_focused_snapshot_excerpt(
    snapshot: str,
    workflow: str = "",
    *,
    max_chars: int = 4500,
) -> str:
    """Build a content-prioritized ARIA excerpt that surfaces dialogs, main/headings, and workflow-relevant lines.

    Prevents large navigation/sidebar headers from crowding out search results, product cards, or modals.
    """
    if not snapshot:
        return ""
    strip_ref = lambda s: re.sub(r"\s*\[(?:ref|cursor|box)=[^\]]+\]", "", s).rstrip()
    raw_lines = [strip_ref(ln) for ln in snapshot.splitlines() if ln.strip() and not ln.strip().startswith(("### ", "```"))]
    if not raw_lines:
        return ""

    full_clean = "\n".join(raw_lines)
    if len(full_clean) <= max_chars:
        return full_clean

    # Extract meaningful workflow terms (>= 3 chars, excluding generic stop words)
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "into", "then", "open",
        "page", "verify", "check", "click", "button", "link", "appears", "appear",
        "visible", "shows", "displays", "exists", "longer", "state", "list",
    }
    wf_terms = [
        t.lower()
        for t in re.findall(r"[a-zA-Z0-9]{3,}", workflow or "")
        if t.lower() not in stop
    ]
    quoted_terms = [q.strip().lower() for q in re.findall(r"""["']([^"'\n]{2,60})["']""", workflow or "") if q.strip()]
    match_terms = list(dict.fromkeys(quoted_terms + wf_terms))[:15]

    selected_indices: set[int] = set()
    # 1. Always keep first 8 lines (Page URL / title)
    for idx in range(min(8, len(raw_lines))):
        selected_indices.add(idx)

    # 2. Always keep open dialog/alertdialog/status/alert regions
    for idx, ln in enumerate(raw_lines):
        low = ln.lstrip().lower()
        if re.match(r"^-\s+(?:dialog|alertdialog|status|alert)\b", low):
            for j in range(idx, min(len(raw_lines), idx + 12)):
                selected_indices.add(j)

    # 3. Prioritize main content / primary headings (level 1-2) and their following content
    content_start: Optional[int] = None
    for idx, ln in enumerate(raw_lines):
        low = ln.lstrip().lower()
        if re.match(r"^-\s+(?:main\b|heading\b.*\[level=[12]\])", low):
            content_start = idx
            break
    if content_start is not None:
        for j in range(content_start, min(len(raw_lines), content_start + 80)):
            selected_indices.add(j)

    # 4. Keep workflow-matched lines with +/- 2 lines of surrounding context
    if match_terms:
        for idx, ln in enumerate(raw_lines):
            low = ln.lower()
            if any(term in low for term in match_terms):
                for j in range(max(0, idx - 2), min(len(raw_lines), idx + 3)):
                    selected_indices.add(j)

    ordered = [raw_lines[i] for i in sorted(selected_indices)]
    out_lines: list[str] = []
    total = 0
    for ln in ordered:
        add_len = len(ln) + 1
        if total + add_len > max_chars:
            break
        out_lines.append(ln)
        total += add_len
    return "\n".join(out_lines)


def parse_modal_dialog_error(error_text: str) -> Optional[dict[str, str]]:
    """Parse Playwright MCP modal-state error into structured dialog metadata."""
    text = str(error_text or "")
    if "browser_handle_dialog" not in text and "Modal state" not in text:
        return None
    m = re.search(
        r'\["(alert|confirm|prompt|beforeunload)"\s+dialog\s+with\s+message\s+"(.*?)"\]',
        text,
        re.S | re.I,
    )
    if m:
        return {"dialog_type": m.group(1).lower(), "message": m.group(2)}
    m_simple = re.search(r'\["(alert|confirm|prompt|beforeunload)"\s+dialog\]', text, re.I)
    if m_simple:
        return {"dialog_type": m_simple.group(1).lower(), "message": ""}
    if "browser_handle_dialog" in text:
        return {"dialog_type": "alert", "message": ""}
    return None


def compact_delta_summary(
    before_url: str,
    after_url: str,
    before_snapshot: str,
    after_snapshot: str,
    *,
    before_controls: Optional[list[dict[str, Any]]] = None,
    after_controls: Optional[list[dict[str, Any]]] = None,
    dialog_events: Optional[list[dict[str, Any]]] = None,
    before_input_values: Optional[dict[str, str]] = None,
    after_input_values: Optional[dict[str, str]] = None,
    max_chars: int = 600,
) -> str:
    """Build a concise URL + control state + dialog + input delta summary capped at ~600 chars."""
    parts: list[str] = []
    if before_url != after_url:
        parts.append(f"URL changed: {before_url} -> {after_url}")
    if dialog_events:
        dlg_strs = [
            f"{d.get('dialog_type', 'alert')}({d.get('action', 'accept')}): {d.get('message', '')!r}"
            for d in dialog_events[:3]
        ]
        parts.append("Dialog handled: " + "; ".join(dlg_strs))
    if before_input_values is not None and after_input_values is not None:
        val_diffs = [
            f"{k}: {before_input_values.get(k, '')!r} -> {v!r}"
            for k, v in after_input_values.items()
            if before_input_values.get(k, "") != v
        ]
        if val_diffs:
            parts.append("Input values changed: " + "; ".join(val_diffs[:4]))
    if before_controls is not None and after_controls is not None:
        state_diffs = diff_control_states(before_controls, after_controls)
        if state_diffs:
            diff_strs = [
                f"{d['role']} \"{d['name']}\"{' [' + d['container_anchor_text'] + ']' if d.get('container_anchor_text') else ''}: {d['attribute']} {d['before']} -> {d['after']}"
                for d in state_diffs[:6]
            ]
            parts.append("Control state changed: " + "; ".join(diff_strs))
    strip_ref = lambda s: re.sub(r"\s*\[ref=[^\]]+\]", "", s).strip()
    before_lines = {strip_ref(ln) for ln in (before_snapshot or "").splitlines() if ln.strip()}
    added = []
    for ln in (after_snapshot or "").splitlines():
        cleaned = strip_ref(ln)
        if cleaned and cleaned not in before_lines and not cleaned.startswith(("### ", "```", "- Page ")):
            added.append(cleaned)
    if added:
        parts.append("New/updated state: " + " | ".join(added[:10]))
    if not parts:
        return "No visible URL or ARIA line changes."
    summary = "; ".join(parts)
    return summary[:max_chars]


def search_snapshot_raw(snapshot: str, query: str, max_results: int = 12) -> list[dict[str, str]]:
    """Search the full unpruned AX snapshot for nodes matching `query` with ref, role, name, and parent context."""
    q = (query or "").strip().lower()
    if not q or not snapshot:
        return []
    matches: list[dict[str, str]] = []
    ancestors: list[tuple[int, str]] = []
    for raw_ln in snapshot.splitlines():
        if not raw_ln.strip() or raw_ln.lstrip().startswith(("### ", "```", "- Page ")):
            continue
        indent = len(raw_ln) - len(raw_ln.lstrip(" "))
        stripped = raw_ln.strip()
        while ancestors and ancestors[-1][0] >= indent:
            ancestors.pop()
        if q in stripped.lower():
            m_ref = re.search(r"\[ref=([^\]]+)\]", stripped)
            if m_ref:
                m_rn = re.match(r"^-\s+(?:'([^']+)'|([a-zA-Z0-9_-]+))(?:\s+\"([^\"]*)\")?", stripped)
                role = ""
                name = ""
                if m_rn:
                    if m_rn.group(1):
                        m_inner = re.match(r"^([a-zA-Z0-9_-]+)\s+\"([^\"]*)\"", m_rn.group(1))
                        if m_inner:
                            role, name = m_inner.group(1), m_inner.group(2)
                    else:
                        role = m_rn.group(2) or ""
                        name = m_rn.group(3) or ""
                if not name and ":" in stripped:
                    name = stripped.split(":", 1)[-1].strip()[:80]
                parent_ctx = " > ".join(p[1] for p in ancestors[-2:])
                matches.append({
                    "ref": m_ref.group(1).strip(),
                    "role": role.lower(),
                    "name": name.strip(),
                    "line": re.sub(r"\s*\[ref=[^\]]+\]", "", stripped)[:120],
                    "parent_context": parent_ctx[:120],
                })
                if len(matches) >= max_results:
                    break
        clean_anc = re.sub(r"\s*\[ref=[^\]]+\]", "", stripped)[:60]
        if clean_anc:
            ancestors.append((indent, clean_anc))
    return matches


def extract_input_values(intent: str) -> list[dict[str, Any]]:
    """Extract candidate input values from the workflow intent and test env."""
    from utils.workflow_grounding import numeric_input_goals

    values: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(val: str, source: str, env_name: Optional[str] = None) -> None:
        if not val or val in seen:
            return
        seen.add(val)
        values.append({
            "id": len(values),
            "value": val,
            "source": source,
            "credential_env": env_name,
        })

    for item in numeric_input_goals(intent):
        _add(str(item.get("value") or ""), "explicit")

    for quoted in re.findall(r"""["']([^"'\n]{1,80})["']""", intent or ""):
        _add(quoted, "explicit")

    if os.environ.get("TEST_USERNAME"):
        _add("${ENV:TEST_USERNAME}", "explicit", "TEST_USERNAME")
    if os.environ.get("TEST_PASSWORD"):
        _add("${ENV:TEST_PASSWORD}", "explicit", "TEST_PASSWORD")
    return values


@dataclass
class ObservedState:
    """Structured snapshot + lossless interactive control inventory."""

    url: str
    snapshot: str
    controls: list[dict[str, Any]]
    rendered_text: str = ""
    dialog_events: list[dict[str, Any]] = field(default_factory=list)
    input_values: dict[str, str] = field(default_factory=dict)
    validation_messages: dict[str, str] = field(default_factory=dict)
    loading_active: bool = False
    observed_wait_ms: int = 0


class LosslessPerception:
    """Wraps Playwright MCP observation without consuming the agent's action budget."""

    def __init__(self, mcp: Any, start_url: str) -> None:
        self.mcp = mcp
        self.start_url = start_url

    async def settle(self, max_settle_checks: int = 2) -> None:
        """Bounded hydration settle that never deducts from max_actions."""
        if not self.mcp or hasattr(getattr(self.mcp, "call_tool", None), "assert_called"):
            return
        check_js = (
            "() => {"
            " const done = document.readyState === 'complete';"
            " const busy = document.querySelector('[aria-busy=\"true\"], .spinner, .loading, [role=\"progressbar\"]');"
            " return done && !busy;"
            "}"
        )
        for _ in range(max_settle_checks):
            try:
                raw = await asyncio.wait_for(
                    self.mcp.call_tool("browser_evaluate", {"function": check_js}),
                    timeout=4.0,
                )
                if "true" in str(raw).lower():
                    return
            except Exception:
                return
            await asyncio.sleep(0.25)

    async def capture_rendered_state(self, fallback_url: str) -> str:
        """Capture bounded rendered page text JSON for downstream IR assertion grounding."""
        if not self.mcp or hasattr(getattr(self.mcp, "call_tool", None), "assert_called"):
            return ""
        script = (
            "() => ({"
            " url: location.href,"
            " text: (document.body && document.body.innerText ? document.body.innerText : '').trim().slice(0, 12000)"
            "})"
        )
        try:
            raw = str(
                await asyncio.wait_for(
                    self.mcp.call_tool("browser_evaluate", {"function": script}),
                    timeout=5.0,
                )
            )
            if "### Result" in raw and '"text"' not in raw:
                return ""
            return raw
        except Exception:
            return ""

    def parse_controls(self, snapshot: str, current_url: str) -> list[dict[str, Any]]:
        """Extract all visible interactive controls, keeping disabled controls, href-less links, and clickable generics."""
        from agents.flow_explorer import AXTreeParser

        cursor_pointer_refs: set[str] = set()
        tabindex_refs: set[str] = set()
        for line in (snapshot or "").splitlines():
            m_ref = re.search(r"\[ref=([^\]]+)\]", line)
            if not m_ref:
                continue
            r_id = m_ref.group(1).strip()
            if "[cursor=pointer]" in line:
                cursor_pointer_refs.add(r_id)
            if "[tabindex=" in line:
                tabindex_refs.add(r_id)

        parser = AXTreeParser()
        standard_nodes: list[tuple[Any, str, str, str, bool, str, Optional[tuple[str, str]]]] = []
        generic_nodes: list[tuple[Any, str, str, str, bool, str, Optional[tuple[str, str]]]] = []
        _CONTAINER_ROLES = {"listitem", "row", "article", "region", "group"}

        def _container_anchor(node: Any, own_name: str) -> str:
            if own_name and 2 <= len(own_name) <= 80:
                return own_name
            for ch in getattr(node, "children", []) or []:
                ch_role = (getattr(ch, "role", "") or "").strip().lower()
                ch_txt = _clean_text(
                    getattr(ch, "inline_text", None)
                    or getattr(ch, "effective_name", None)
                    or getattr(ch, "name", "")
                    or ""
                )
                if ch_txt and 2 <= len(ch_txt) <= 80 and ch_role not in ("button", "checkbox", "radio"):
                    return ch_txt
                if ch_role in ("text", "generic", "heading", "link", "cell", "gridcell") and not ch_txt:
                    nested = _container_anchor(ch, "")
                    if nested:
                        return nested
            return ""

        def _clean_text(raw: str) -> str:
            cleaned = re.sub(r"[\ue000-\uf8ff]+", " ", raw or "")
            return re.sub(r"\s+", " ", cleaned).strip()

        def _has_interactive_child_with_name(node: Any, target_name: str) -> bool:
            t_low = target_name.lower()
            for ch in getattr(node, "children", []) or []:
                ch_role = (getattr(ch, "role", "") or "").strip().lower()
                ch_name = _clean_text(getattr(ch, "effective_name", None) or getattr(ch, "name", "") or "")
                if ch_role in INTERACTIVE_ROLES and ch_name.lower() == t_low:
                    return True
                if _has_interactive_child_with_name(ch, target_name):
                    return True
            return False

        def _generic_label(node: Any) -> str:
            direct = _clean_text(getattr(node, "effective_name", None) or getattr(node, "name", "") or "")
            if direct:
                return direct
            parts: list[str] = []
            for ch in getattr(node, "children", []) or []:
                ch_role = (getattr(ch, "role", "") or "").strip().lower()
                if ch_role in ("text", "generic", ""):
                    txt = _clean_text(
                        getattr(ch, "inline_text", None)
                        or getattr(ch, "effective_name", None)
                        or getattr(ch, "name", "")
                        or ""
                    )
                    if txt:
                        parts.append(txt)
            return re.sub(r"\s+", " ", " ".join(parts)).strip()

        def _visit(node: Any, container_anc: Optional[tuple[str, str]] = None) -> None:
            role = (getattr(node, "role", "") or "").strip().lower()
            attrs = getattr(node, "attributes", None) or {}
            name = (
                getattr(node, "effective_name", None)
                or getattr(node, "name", "")
                or attrs.get("aria-label")
                or attrs.get("title")
                or ""
            ).strip()
            ref = (getattr(node, "ref", "") or "").strip()
            disabled = bool(getattr(node, "disabled", False))
            raw_url = (getattr(node, "url", None) or "").strip()

            next_anc = container_anc
            if role in _CONTAINER_ROLES:
                anc_txt = _container_anchor(node, _clean_text(name))
                if anc_txt:
                    next_anc = (role, anc_txt)

            if role in INTERACTIVE_ROLES and ref:
                if role != "link" or name or raw_url:
                    resolved_url = (
                        urljoin(current_url, raw_url)
                        if raw_url and not raw_url.startswith(("#", "javascript:", "mailto:", "tel:"))
                        else raw_url
                    )
                    standard_nodes.append((node, role, name or role, ref, disabled, resolved_url, container_anc))
            elif role == "generic" and ref and not disabled and len(generic_nodes) < 30:
                explicit_name = _clean_text(
                    getattr(node, "effective_name", None)
                    or getattr(node, "name", "")
                    or attrs.get("aria-label")
                    or ""
                )
                has_interactivity = ref in cursor_pointer_refs or ref in tabindex_refs
                has_explicit_name = bool(
                    explicit_name
                    and 2 <= len(explicit_name) <= 60
                    and re.search(r"[a-zA-Z]{2,}", explicit_name)
                )
                if has_interactivity or has_explicit_name:
                    g_name = _generic_label(node)
                    if g_name and len(g_name) <= 80 and not _has_interactive_child_with_name(node, g_name):
                        generic_nodes.append((node, "generic", g_name, ref, False, "", container_anc))

            for child in getattr(node, "children", []) or []:
                _visit(child, next_anc)

        for root in parser.parse(snapshot or ""):
            _visit(root)

        # Keep standard interactive roles prioritized ahead of clickable generic nodes
        raw_nodes = standard_nodes + generic_nodes

        role_name_totals: dict[tuple[str, str], int] = {}
        for _, role, name, _, _, _, _ in raw_nodes:
            role_name_totals[(role, name)] = role_name_totals.get((role, name), 0) + 1

        role_name_seen: dict[tuple[str, str], int] = {}
        controls: list[dict[str, Any]] = []
        for node, role, name, ref, disabled, resolved_url, container_anc in raw_nodes:
            key = (role, name)
            obs_idx = role_name_seen.get(key, 0)
            role_name_seen[key] = obs_idx + 1
            obs_cnt = role_name_totals[key]
            is_cred = bool(re.search(r"\b(?:user|email|login|pass)\b", name, re.I))
            state_str = "disabled" if disabled else "{}"
            field_meta = {
                "type": "password" if re.search(r"\bpass", name, re.I) else ("text" if role in ("textbox", "searchbox") else ""),
                "name": "",
                "id": "",
                "autocomplete": "",
                "label": name,
                "placeholder": name if role in ("textbox", "searchbox") else "",
                "value": getattr(node, "value", None) or "",
            }
            ctrl_entry: dict[str, Any] = {
                "id": len(controls),
                "ref": ref,
                "role": role,
                "name": name,
                "disabled": disabled,
                "state": state_str,
                "url": resolved_url,
                "observed_count": str(obs_cnt),
                "observed_index": str(obs_idx),
                "context_count": str(obs_cnt),
                "context_index": str(obs_idx),
                "field": str(field_meta),
                "credential_context": str(is_cred),
                "value": getattr(node, "value", None) or "",
                "checked": getattr(node, "checked", None),
                "selected": getattr(node, "selected", None),
                "expanded": getattr(node, "expanded", None),
            }
            if container_anc and container_anc[1] and container_anc[1].lower() != name.lower():
                ctrl_entry["container_anchor_text"] = container_anc[1]
                if obs_cnt > 1 or container_anc[0] in ("row", "listitem", "region", "group", "article", "dialog"):
                    ctrl_entry["container"] = {"role": container_anc[0], "anchor": container_anc[1]}
            elif obs_cnt > 1:
                # Generic card/sibling context hint for duplicate controls inside non-landmark containers
                parent = getattr(node, "parent", None)
                if parent is not None:
                    fallback_sib = ""
                    for sib in getattr(parent, "children", []) or []:
                        if sib is node:
                            continue
                        sib_role = (getattr(sib, "role", "") or "").strip().lower()
                        if sib_role in ("paragraph", "heading", "link", "text"):
                            sib_txt = _clean_text(
                                getattr(sib, "inline_text", None)
                                or getattr(sib, "effective_name", None)
                                or getattr(sib, "name", "")
                                or ""
                            )
                            if sib_txt and 2 <= len(sib_txt) <= 60 and sib_txt.lower() != name.lower():
                                is_price_only = bool(re.match(r"^(?:[$€£¥]|rs\.?)\s*[\d,.]+$", sib_txt, re.I))
                                if not is_price_only and re.search(r"[a-zA-Z]{2,}", sib_txt):
                                    ctrl_entry["container_anchor_text"] = sib_txt
                                    break
                                if not fallback_sib:
                                    fallback_sib = sib_txt
                    if "container_anchor_text" not in ctrl_entry and fallback_sib:
                        ctrl_entry["container_anchor_text"] = fallback_sib
            controls.append(ctrl_entry)
        return controls

    async def capture_input_probe(self) -> tuple[dict[str, str], dict[str, str], bool]:
        """Lightweight read-only DOM probe collecting live input values (including open shadow DOM), validation messages, and active loading indicators."""
        if not self.mcp or hasattr(getattr(self.mcp, "call_tool", None), "assert_called"):
            return {}, {}, False
        script = (
            "() => {"
            "  const vals = {}; const invalid = {}; let idx = 0; let loading = false;"
            "  const isVis = (el) => {"
            "    if (!el || !el.isConnected) return false;"
            "    const dlg = el.closest && el.closest('dialog');"
            "    if (dlg && !dlg.open) return false;"
            "    if (el.offsetParent === null) {"
            "      const cs0 = window.getComputedStyle(el);"
            "      if (!cs0 || cs0.position !== 'fixed') return false;"
            "    }"
            "    const cs = window.getComputedStyle(el);"
            "    if (!cs || cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;"
            "    const r = el.getBoundingClientRect();"
            "    return r.width > 0 && r.height > 0;"
            "  };"
            "  const walk = (root) => {"
            "    if (!root || !root.querySelectorAll) return;"
            "    for (const el of root.querySelectorAll('input, textarea, select')) {"
            "      const tag = (el.tagName || '').toLowerCase();"
            "      const type = (el.type || '').toLowerCase();"
            "      if (type === 'hidden' || type === 'submit' || type === 'button') continue;"
            "      const lbl = (el.getAttribute('aria-label') || el.placeholder || el.id || el.name || `${tag}_${idx}`).trim();"
            "      idx += 1;"
            "      const key = vals[lbl] === undefined ? lbl : `${lbl}_${idx}`;"
            "      if (type === 'password') { vals[key] = el.value ? '[FILLED]' : ''; }"
            "      else if (type === 'checkbox' || type === 'radio') { vals[key] = el.checked ? 'true' : 'false'; }"
            "      else { vals[key] = String(el.value || '').slice(0, 200); }"
            "      if (isVis(el) && el.validity && !el.validity.valid && el.validationMessage) {"
            "        invalid[key] = String(el.validationMessage).slice(0, 160);"
            "      }"
            "    }"
            "    for (const errEl of root.querySelectorAll('.error, [role=\"alert\"], [aria-invalid=\"true\"]')) {"
            "      if (!isVis(errEl)) continue;"
            "      const et = (errEl.innerText || errEl.textContent || '').trim();"
            "      if (et && et.length <= 160) invalid[`inline_${Object.keys(invalid).length}`] = et;"
            "    }"
            "    if (!loading) {"
            "      for (const sp of root.querySelectorAll('[aria-busy=\"true\"], [role=\"progressbar\"], #spinner, .spinner, .loading, [class*=\"spinner\"], [class*=\"loading\"]')) {"
            "        if (isVis(sp)) { loading = true; break; }"
            "      }"
            "    }"
            "    for (const host of root.querySelectorAll('*')) {"
            "      if (host.shadowRoot) walk(host.shadowRoot);"
            "    }"
            "  };"
            "  walk(document);"
            "  return { values: vals, invalid, loading };"
            "}"
        )
        try:
            raw = str(
                await asyncio.wait_for(
                    self.mcp.call_tool("browser_evaluate", {"function": script}),
                    timeout=4.0,
                )
            )
            payload = raw
            if "### Result" in payload:
                payload = payload.split("### Result", 1)[-1].split("### Ran", 1)[0].strip()
            m_json = re.search(r"\{.*\}", payload, re.S)
            if not m_json:
                return {}, {}, False
            parsed = json.loads(m_json.group(0))
            if not isinstance(parsed, dict):
                return {}, {}, False
            vals = {str(k): str(v) for k, v in (parsed.get("values") or {}).items() if k}
            invalid = {str(k): str(v) for k, v in (parsed.get("invalid") or {}).items() if k and v}
            loading = bool(parsed.get("loading", False))
            return vals, invalid, loading
        except Exception:
            return {}, {}, False

    async def observe(
        self,
        fallback_url: str,
        *,
        include_rendered: bool = False,
        max_hydration_wait_s: float = 10.0,
    ) -> ObservedState:
        """Capture current AX snapshot and lossless control list with modal dialog recovery and SPA hydration wait."""
        dialog_events: list[dict[str, Any]] = []
        await self.settle(max_settle_checks=1)
        snapshot = ""
        for _ in range(4):
            try:
                snapshot = str(await self.mcp.call_tool("browser_snapshot", {}))
                break
            except Exception as snap_exc:
                dlg_meta = parse_modal_dialog_error(str(snap_exc))
                if dlg_meta is None:
                    raise
                await self.mcp.call_tool("browser_handle_dialog", {"accept": True})
                dialog_events.append({
                    "dialog_type": dlg_meta.get("dialog_type", "alert"),
                    "message": dlg_meta.get("message", ""),
                    "handled": True,
                    "action": "accept",
                    "prompt_text": None,
                })
                await asyncio.sleep(0.2)
        else:
            snapshot = str(await self.mcp.call_tool("browser_snapshot", {}))

        url = extract_page_url(snapshot, fallback_url)
        controls = self.parse_controls(snapshot, url)

        # Cold-boot / SPA transition path: poll up to max_hydration_wait_s when 0 interactive controls are mounted
        if not controls and not hasattr(getattr(self.mcp, "call_tool", None), "assert_called"):
            elapsed = 0.0
            poll_interval = 1.0
            while elapsed < max_hydration_wait_s:
                await asyncio.sleep(poll_interval)
                elapsed += poll_interval
                snapshot = str(await self.mcp.call_tool("browser_snapshot", {}))
                url = extract_page_url(snapshot, fallback_url)
                controls = self.parse_controls(snapshot, url)
                if controls:
                    break

        rendered = await self.capture_rendered_state(url) if include_rendered else ""
        input_vals, invalid_msgs, loading_active = await self.capture_input_probe() if include_rendered else ({}, {}, False)
        return ObservedState(
            url=url,
            snapshot=snapshot,
            controls=controls,
            rendered_text=rendered,
            dialog_events=dialog_events,
            input_values=input_vals,
            validation_messages=invalid_msgs,
            loading_active=loading_active,
        )

    async def generate_locator(self, target: dict[str, Any]) -> str:
        """Ground a target control's strict Playwright locator via MCP."""
        ref = str(target.get("ref") or "")
        if not ref or ref.startswith(("iframe:", "shadow:", "cursor:")):
            return ""
        try:
            raw = await asyncio.wait_for(
                self.mcp.call_tool(
                    "browser_generate_locator",
                    {"target": ref, "element": target.get("name", "")},
                ),
                timeout=5.0,
            )
            text = str(raw)
            if "### Result" in text:
                text = text.split("### Result", 1)[-1].split("### Ran", 1)[0].strip()
            text = text.strip().strip("`").strip()
            if text.startswith("page."):
                text = text[len("page."):]
            if text.startswith(("getBy", "locator(", "frameLocator(")) and len(text) < 240:
                return text
        except Exception:
            pass
        return ""

    async def verify_locator_uniqueness(self, canonical_expr: str) -> Optional[int]:
        """Verify live Playwright strict-mode count() for a parser-validated canonical locator expression."""
        if not canonical_expr:
            return None
        code = f"async (page) => {{ return await page.{canonical_expr}.count(); }}"
        try:
            raw = await asyncio.wait_for(
                self.mcp.call_tool("browser_run_code_unsafe", {"code": code}),
                timeout=5.0,
            )
            text = str(raw)
            if "### Result" in text:
                text = text.split("### Result", 1)[-1].split("### Ran", 1)[0].strip()
            m_int = re.search(r"-?\d+", text.strip())
            if m_int:
                val = int(m_int.group(0))
                return val if val >= 0 else None
        except Exception:
            pass
        return None

    async def capture_and_verify_locator(self, target: dict[str, Any]) -> bool:
        """Capture live Playwright locator, strip .first()/.nth(), scope naked interactive roles, and verify count() === 1."""
        from utils.locator_parser import (
            NARROW_SEMANTIC_CONTAINERS,
            ParsedLocator,
            attach_narrow_container,
            parse_raw_locator_expr,
            serialize_parsed_locator,
            strip_trailing_index,
        )

        raw = str(target.get("playwright_locator") or "").strip()
        if not raw:
            raw = await self.generate_locator(target)
            if raw:
                target["playwright_locator"] = raw

        c_dict = target.get("container") if isinstance(target.get("container"), dict) else {}
        c_role = str(c_dict.get("role") or "").strip().lower()
        c_anchor = str(c_dict.get("anchor") or target.get("container_anchor_text") or "").strip()

        parsed = parse_raw_locator_expr(raw) if raw else None
        if parsed is None:
            # v1.2 Polish: When browser_generate_locator returns raw CSS (or empty) for an input
            # inside a narrow semantic container (e.g. table row with sibling label cell), synthesize
            # a Rule 13-compliant container-scoped locator and verify count() === 1 live.
            tgt_role = str(target.get("role") or "").strip().lower()
            tgt_name = str(target.get("name") or "").strip()
            real_name = tgt_name if (tgt_name and tgt_name.lower() != tgt_role) else None
            if tgt_role and c_role in NARROW_SEMANTIC_CONTAINERS and c_anchor:
                from utils.ir_compiler import extract_frames_from_playwright_locator

                lead_frames = tuple(extract_frames_from_playwright_locator(raw)) if raw else ()
                synth_base = ParsedLocator(
                    frames=lead_frames,
                    method="getByRole",
                    role=tgt_role,
                    value=real_name,
                    exact=bool(real_name),
                )
                scoped = attach_narrow_container(synth_base, c_role, c_anchor)
                if scoped is not None:
                    canonical = serialize_parsed_locator(scoped, include_index=False)
                    cnt = await self.verify_locator_uniqueness(canonical)
                    if cnt == 1:
                        target["captured_locator"] = canonical
                        target["captured_locator_count"] = 1
                        target["captured_locator_verified"] = True
                        return True
                    target["captured_locator_verified"] = False
                    target["captured_locator_count"] = cnt
                    return False
            # v1.2.1 Refinement 1: Named clickable generic without narrow container -> try getByLabel then getByText live
            if tgt_role == "generic" and real_name:
                from utils.ir_compiler import extract_frames_from_playwright_locator

                lead_frames = tuple(extract_frames_from_playwright_locator(raw)) if raw else ()
                for cand_method in ("getByLabel", "getByText"):
                    cand_parsed = ParsedLocator(
                        frames=lead_frames,
                        method=cand_method,  # type: ignore[arg-type]
                        value=real_name,
                        exact=True,
                    )
                    canonical = serialize_parsed_locator(cand_parsed, include_index=False)
                    cnt = await self.verify_locator_uniqueness(canonical)
                    if cnt == 1:
                        target["captured_locator"] = canonical
                        target["captured_locator_count"] = 1
                        target["captured_locator_verified"] = True
                        return True
            target["captured_locator_verified"] = False
            target["captured_locator_count"] = None
            return False

        # Mandatory Fix 1: always evaluate count() on the un-indexed base locator (no .first()/.nth() illusion)
        base = strip_trailing_index(parsed)

        # Mandatory Fix 3: two-step parsing before Rule 13 — scope naked interactive roles to a narrow container live
        if base.is_naked_interactive_role:
            scoped = attach_narrow_container(base, c_role, c_anchor) if (c_role and c_anchor) else None
            if scoped is None:
                target["captured_locator_verified"] = False
                target["captured_locator_count"] = None
                return False
            canonical = serialize_parsed_locator(scoped, include_index=False)
            cnt = await self.verify_locator_uniqueness(canonical)
            if cnt == 1:
                target["captured_locator"] = canonical
                target["captured_locator_count"] = 1
                target["captured_locator_verified"] = True
                return True
            target["captured_locator_verified"] = False
            target["captured_locator_count"] = cnt
            return False

        # Mandatory Fix 2: canonical serialization (json.dumps + exact-flag parity) before live count() check
        canonical = serialize_parsed_locator(base, include_index=False)
        cnt = await self.verify_locator_uniqueness(canonical)
        if cnt == 1:
            target["captured_locator"] = canonical
            target["captured_locator_count"] = 1
            target["captured_locator_verified"] = True
            return True

        # If ambiguous (count > 1), attempt a single narrow-container scoping pass while browser is open
        if cnt is not None and cnt > 1 and c_role and c_anchor:
            scoped = attach_narrow_container(base, c_role, c_anchor)
            if scoped is not None:
                scoped_canonical = serialize_parsed_locator(scoped, include_index=False)
                scnt = await self.verify_locator_uniqueness(scoped_canonical)
                if scnt == 1:
                    target["captured_locator"] = scoped_canonical
                    target["captured_locator_count"] = 1
                    target["captured_locator_verified"] = True
                    return True

        target["captured_locator_verified"] = False
        target["captured_locator_count"] = cnt
        return False

    async def execute_action(
        self,
        action: str,
        target: dict[str, Any],
        current_url: str,
        *,
        text: str = "",
        literal_text: str = "",
        option_value: str = "",
        key: str = "Escape",
        wait_seconds: Optional[float] = None,
        wait_text: Optional[str] = None,
        wait_text_gone: Optional[str] = None,
        dialog_accept: bool = True,
        prompt_text: Optional[str] = None,
        submit: bool = False,
    ) -> tuple[ObservedState, bool]:
        """Dispatch an allowed MCP action and return (after_state, state_delta_non_empty)."""
        before_state = await self.observe(current_url, include_rendered=True)
        if action in ("click", "hover", "type", "select") and not target.get("captured_locator_verified"):
            await self.capture_and_verify_locator(target)

        explicit_dialogs: list[dict[str, Any]] = []
        if action == "navigate_back":
            await self.mcp.call_tool("browser_navigate_back", {})
        elif action == "press_key":
            await self.mcp.call_tool("browser_press_key", {"key": key or "Escape"})
        elif action == "handle_dialog":
            dlg_args: dict[str, Any] = {"accept": bool(dialog_accept)}
            if prompt_text:
                dlg_args["promptText"] = str(prompt_text)
            await self.mcp.call_tool("browser_handle_dialog", dlg_args)
            explicit_dialogs.append({
                "dialog_type": "confirm" if not dialog_accept else "alert",
                "message": "",
                "handled": True,
                "action": "accept" if dialog_accept else "dismiss",
                "prompt_text": str(prompt_text) if prompt_text else None,
            })
        elif action == "wait":
            has_cond = bool((wait_text and wait_text.strip()) or (wait_text_gone and wait_text_gone.strip()))
            max_wait = 20.0 if has_cond else 5.0
            default_wait = 15.0 if has_cond else 2.0
            clamped = max(1.0, min(max_wait, float(wait_seconds if wait_seconds is not None else default_wait)))
            wait_args: dict[str, Any] = {}
            if wait_text and wait_text.strip():
                wait_args["text"] = wait_text.strip()
                wait_args["time"] = clamped
            elif wait_text_gone and wait_text_gone.strip():
                wait_args["textGone"] = wait_text_gone.strip()
                wait_args["time"] = clamped
            else:
                wait_args["time"] = clamped
            try:
                await asyncio.wait_for(
                    self.mcp.call_tool("browser_wait_for", wait_args),
                    timeout=clamped + 5.0,
                )
            except Exception:
                await asyncio.sleep(min(clamped, 5.0))
        elif action == "reload":
            await self.mcp.call_tool("browser_navigate", {"url": current_url})
        elif action == "click":
            await self.mcp.call_tool(
                "browser_click",
                {"target": target["ref"], "element": target.get("name", "")},
            )
        elif action == "hover":
            await self.mcp.call_tool(
                "browser_hover",
                {"target": target["ref"], "element": target.get("name", "")},
            )
        elif action == "type":
            actual_text = text
            if actual_text == "${ENV:TEST_USERNAME}":
                actual_text = os.environ.get("TEST_USERNAME") or literal_text or actual_text
            elif actual_text == "${ENV:TEST_PASSWORD}":
                actual_text = os.environ.get("TEST_PASSWORD") or literal_text or actual_text
            await self.mcp.call_tool(
                "browser_type",
                {
                    "target": target["ref"],
                    "element": target.get("name", ""),
                    "text": actual_text,
                    "submit": submit,
                },
            )
        elif action == "select":
            await self.mcp.call_tool(
                "browser_select_option",
                {
                    "target": target["ref"],
                    "element": target.get("name", ""),
                    "values": [option_value],
                },
            )

        await asyncio.sleep(0.3)
        after_state = await self.observe(current_url, include_rendered=True)
        # v1.1.1 Fix 5: When a click triggers a visible loading indicator (spinner/progressbar/aria-busy),
        # wait deterministically up to 18s for loading to settle so async responses appear in the action delta.
        if action == "click" and after_state.loading_active and not hasattr(getattr(self.mcp, "call_tool", None), "assert_called"):
            wait_t0 = asyncio.get_running_loop().time()
            waited_s = 0.0
            while after_state.loading_active and waited_s < 18.0:
                try:
                    await asyncio.wait_for(
                        self.mcp.call_tool("browser_wait_for", {"time": 1.5}),
                        timeout=4.0,
                    )
                except Exception:
                    await asyncio.sleep(1.5)
                waited_s += 1.5
                _, _, still_loading = await self.capture_input_probe()
                if not still_loading:
                    after_state = await self.observe(current_url, include_rendered=True)
                    break
            else:
                after_state = await self.observe(current_url, include_rendered=True)
            after_state.observed_wait_ms = max(int(waited_s * 1000), int((asyncio.get_running_loop().time() - wait_t0) * 1000))
        if explicit_dialogs:
            after_state.dialog_events = explicit_dialogs + list(after_state.dialog_events)
        delta = diff_snapshots(before_state.snapshot, after_state.snapshot)
        non_empty = bool(
            after_state.url != before_state.url
            or delta.changed
            or delta.additions
            or delta.removals
            or after_state.dialog_events
            or after_state.input_values != before_state.input_values
        )
        return after_state, non_empty

    async def execute_fill_form(
        self,
        entries: list[dict[str, Any]],
        current_url: str,
    ) -> tuple[ObservedState, bool]:
        """Execute a grounded form fill batch via MCP browser_fill_form (with deterministic sequential fallback)."""
        before_state = await self.observe(current_url, include_rendered=True)
        mcp_fields: list[dict[str, str]] = []
        _ROLE_TO_FIELD_TYPE = {
            "textbox": "textbox",
            "searchbox": "textbox",
            "spinbutton": "textbox",
            "combobox": "combobox",
            "checkbox": "checkbox",
            "radio": "radio",
            "slider": "slider",
        }
        for item in entries:
            tgt = item["target"]
            if not tgt.get("captured_locator_verified"):
                await self.capture_and_verify_locator(tgt)
            ftype = _ROLE_TO_FIELD_TYPE.get(str(tgt.get("role") or "textbox").lower(), "textbox")
            mcp_fields.append({
                "target": str(tgt["ref"]),
                "name": str(tgt.get("name") or ftype),
                "type": ftype,
                "value": str(item["literal_value"]),
            })

        try:
            await self.mcp.call_tool("browser_fill_form", {"fields": mcp_fields})
        except Exception:
            # Deterministic sequential fallback inside executor without extra LLM turns
            for item, mf in zip(entries, mcp_fields):
                tgt = item["target"]
                ftype = mf["type"]
                if ftype == "combobox":
                    await self.mcp.call_tool(
                        "browser_select_option",
                        {"target": tgt["ref"], "element": tgt.get("name", ""), "values": [mf["value"]]},
                    )
                elif ftype in ("checkbox", "radio"):
                    await self.mcp.call_tool(
                        "browser_click",
                        {"target": tgt["ref"], "element": tgt.get("name", "")},
                    )
                else:
                    await self.mcp.call_tool(
                        "browser_type",
                        {"target": tgt["ref"], "element": tgt.get("name", ""), "text": mf["value"], "submit": False},
                    )

        await asyncio.sleep(0.3)
        after_state = await self.observe(current_url, include_rendered=True)
        delta = diff_snapshots(before_state.snapshot, after_state.snapshot)
        non_empty = bool(
            after_state.url != before_state.url
            or delta.changed
            or delta.additions
            or delta.removals
            or after_state.dialog_events
            or after_state.input_values != before_state.input_values
        )
        return after_state, non_empty
