"""Lossless browser perception and MCP action execution adapter for FlowExplorerV2."""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urljoin, urlparse, urlunparse

from agents.explorer_v2.dom_probes import (
    DOM_PROBE_JS,
    build_aria_select_js,
    build_clear_and_set_input_js,
    build_occluded_click_fallback_js,
    build_occlusion_and_overlay_diagnostic_js,
    build_scroll_js,
)
from agents.explorer_v2.stage1_hygiene import (
    build_custom_popover_select_js,
    build_region_aware_rendered_js,
    extract_http_status,
    extract_page_title,
    is_fatal_landing_error,
    strip_pua_icons,
)
from utils.ax_snapshot_engine import diff_snapshots

_ENV_PLACEHOLDER_RE = re.compile(r"\$\{ENV:([A-Za-z_][A-Za-z0-9_]*)\}")


class MissingSecretEnvError(RuntimeError):
    """Fail-closed error raised when an action payload references an unset ${ENV:VAR}."""


def resolve_action_secrets(
    payload: Any,
    *,
    env: Optional[dict[str, str]] = None,
) -> tuple[Any, dict[str, str]]:
    """Single pre-dispatch choke point resolving ${ENV:VAR} placeholders across str/list/dict payloads.

    Returns (resolved_payload, reverse_scrub_map) where reverse_scrub_map maps each resolved secret
    string back to its `${ENV:VAR}` token for log/prompt/trace scrubbing.
    Raises MissingSecretEnvError (`INFRA_ERROR: MISSING_ENV_VAR: ...`) if any referenced env var is unset/empty.
    """
    source_env = env if env is not None else os.environ
    scrub_map: dict[str, str] = {}

    def _walk(obj: Any) -> Any:
        if isinstance(obj, str):
            def _sub(match: re.Match[str]) -> str:
                var_name = match.group(1)
                val = source_env.get(var_name)
                if val is None or val == "":
                    raise MissingSecretEnvError(
                        f"INFRA_ERROR: MISSING_ENV_VAR: Required environment variable '{var_name}' is not set."
                    )
                scrub_map[val] = f"${{ENV:{var_name}}}"
                return val

            return _ENV_PLACEHOLDER_RE.sub(_sub, obj)
        if isinstance(obj, list):
            return [_walk(x) for x in obj]
        if isinstance(obj, dict):
            return {k: _walk(v) for k, v in obj.items()}
        return obj

    return _walk(payload), scrub_map


def scrub_secret_values(value: Any, secret_map: Optional[dict[str, str]] = None) -> Any:
    """Replace resolved secret values with their `${ENV:VAR}` placeholders across strings, lists, and dicts."""
    if not secret_map:
        return value
    ordered = sorted(
        ((k, v) for k, v in secret_map.items() if k),
        key=lambda kv: len(kv[0]),
        reverse=True,
    )
    if not ordered:
        return value

    def _walk(obj: Any) -> Any:
        if isinstance(obj, str):
            out = obj
            for secret_val, token in ordered:
                if secret_val in out:
                    out = out.replace(secret_val, token)
            return out
        if isinstance(obj, list):
            return [_walk(x) for x in obj]
        if isinstance(obj, dict):
            return {k: _walk(v) for k, v in obj.items()}
        return obj

    return _walk(value)


INTERACTIVE_ROLES = frozenset({
    "button",
    "link",
    "textbox",
    "searchbox",
    "spinbutton",
    "combobox",
    "listbox",
    "slider",
    "checkbox",
    "radio",
    "switch",
    "tab",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "option",
})


def _is_mock_mcp(mcp: Any) -> bool:
    """Return True when MCP is absent or a unit-test AsyncMock/MagicMock."""
    return not mcp or hasattr(getattr(mcp, "call_tool", None), "assert_called")


def _extract_json_from_mcp_result(raw: Any) -> Optional[dict[str, Any]]:
    """Extract a JSON object from a Playwright MCP browser_evaluate response string."""
    payload = str(raw or "")
    if "### Result" in payload:
        payload = payload.split("### Result", 1)[-1].split("### Ran", 1)[0].strip()
    m_json = re.search(r"\{.*\}", payload, re.S)
    if not m_json:
        return None
    try:
        parsed = json.loads(m_json.group(0))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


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
    if action in ("type", "select", "press_key", "wait", "scroll"):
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
        for attr in ("checked", "disabled", "expanded", "selected", "pressed"):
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
    delta_lines: Optional[list[str]] = None,
) -> str:
    """Build a priority-tiered ARIA excerpt that guarantees header/dialogs and delta/workflow matches
    fit before filling remaining budget with <main> content.
    Prevents large hero/nav regions from starving filtered tables, search results, or modals.
    """
    if not snapshot:
        return ""
    strip_ref = lambda s: re.sub(r"\s*\[(?:ref|cursor|box)=[^\]]+\]", "", s).rstrip()
    raw_lines = [
        strip_ref(ln)
        for ln in snapshot.splitlines()
        if ln.strip() and not ln.strip().startswith(("### ", "```"))
    ]
    if not raw_lines:
        return ""
    full_clean = "\n".join(raw_lines)
    if len(full_clean) <= max_chars:
        return full_clean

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
    quoted_terms = [
        q.strip().lower() for q in re.findall(r"""["']([^"'\n]{2,60})["']""", workflow or "") if q.strip()
    ]
    match_terms = list(dict.fromkeys(quoted_terms + wf_terms))[:15]

    # Tier 1: Page URL/Title header + open dialogs/alerts/status regions
    tier1_indices: list[int] = list(range(min(8, len(raw_lines))))
    for idx, ln in enumerate(raw_lines):
        low = ln.lstrip().lower()
        if re.match(r"^-\s+(?:dialog|alertdialog|status|alert)\b", low):
            tier1_indices.extend(range(idx, min(len(raw_lines), idx + 12)))

    # Tier 2: Newly changed delta lines + workflow-matched lines (+/- 2 lines context)
    tier2_indices: list[int] = []
    if delta_lines:
        delta_norm = {strip_ref(dl).strip().lower() for dl in delta_lines if dl and dl.strip()}
        for idx, ln in enumerate(raw_lines):
            if ln.strip().lower() in delta_norm:
                tier2_indices.extend(range(max(0, idx - 1), min(len(raw_lines), idx + 2)))
    if match_terms:
        for idx, ln in enumerate(raw_lines):
            low = ln.lower()
            if any(term in low for term in match_terms):
                tier2_indices.extend(range(max(0, idx - 2), min(len(raw_lines), idx + 3)))

    # Tier 3: Main content / primary headings (level 1-2) to fill leftover budget
    tier3_indices: list[int] = []
    content_start: Optional[int] = None
    for idx, ln in enumerate(raw_lines):
        low = ln.lstrip().lower()
        if re.match(r"^-\s+(?:main\b|heading\b.*\[level=[12]\])", low):
            content_start = idx
            break
    if content_start is not None:
        tier3_indices.extend(range(content_start, min(len(raw_lines), content_start + 90)))
    else:
        tier3_indices.extend(range(min(8, len(raw_lines)), min(len(raw_lines), 90)))

    accepted: set[int] = set()
    used_chars = 0

    def _allocate(indices: list[int], tier_cap: int) -> None:
        nonlocal used_chars
        tier_used = 0
        for idx in indices:
            if idx in accepted or not (0 <= idx < len(raw_lines)):
                continue
            add_len = len(raw_lines[idx]) + 1
            if used_chars + add_len > max_chars:
                continue
            if tier_used + add_len > tier_cap:
                continue
            accepted.add(idx)
            used_chars += add_len
            tier_used += add_len

    _allocate(tier1_indices, int(max_chars * 0.30))
    _allocate(tier2_indices, int(max_chars * 0.55))
    _allocate(tier3_indices, max_chars - used_chars)
    # If Tier 3 didn't fill remaining space, allow leftover Tier 2 matches to claim it
    if used_chars < max_chars:
        _allocate(tier2_indices, max_chars - used_chars)

    return "\n".join(raw_lines[i] for i in sorted(accepted))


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
    transient_events: Optional[list[dict[str, Any]]] = None,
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
    if transient_events:
        toast_texts: list[str] = []
        seen_t: set[str] = set()
        for t in transient_events:
            txt = str(t.get("text") or "").strip() if isinstance(t, dict) else ""
            if txt and txt.lower() not in seen_t:
                seen_t.add(txt.lower())
                toast_texts.append(txt)
                if len(toast_texts) >= 3:
                    break
        if toast_texts:
            parts.append(f"Transient toast/status observed: {'; '.join(repr(x) for x in toast_texts)}")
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
    strip_ref = lambda s: re.sub(r"\s*\[(?:ref|cursor|box)=[^\]]+\]", "", s).strip()
    before_lines_list = [
        strip_ref(ln)
        for ln in (before_snapshot or "").splitlines()
        if strip_ref(ln) and not strip_ref(ln).startswith(("### ", "```", "- Page "))
    ]
    after_lines_list = [
        strip_ref(ln)
        for ln in (after_snapshot or "").splitlines()
        if strip_ref(ln) and not strip_ref(ln).startswith(("### ", "```", "- Page "))
    ]
    before_lines = set(before_lines_list)
    after_lines = set(after_lines_list)
    added = [ln for ln in after_lines_list if ln not in before_lines]
    removed = [ln for ln in before_lines_list if ln not in after_lines]
    if added or removed:
        if before_url == after_url and added:
            if removed:
                parts.append(
                    "In-place DOM change (same URL, previous action succeeded): "
                    f"BEFORE [{' | '.join(removed[:4])}] -> AFTER [{' | '.join(added[:6])}]"
                )
            else:
                parts.append(
                    "In-place DOM change (same URL, previous action succeeded): "
                    + " | ".join(added[:8])
                )
        elif added:
            parts.append("New/updated state: " + " | ".join(added[:10]))
    if not parts:
        return "No visible URL or ARIA line changes."
    summary = "; ".join(parts)
    return summary[: max(max_chars, 750)]


def extract_added_snapshot_lines(before_snapshot: str, after_snapshot: str, limit: int = 25) -> list[str]:
    """Return newly added/updated ARIA lines between two snapshots for Tier-2 excerpt prioritization."""
    strip_ref = lambda s: re.sub(r"\s*\[(?:ref|cursor|box)=[^\]]+\]", "", s).strip()
    before_lines = {strip_ref(ln) for ln in (before_snapshot or "").splitlines() if ln.strip()}
    added: list[str] = []
    for ln in (after_snapshot or "").splitlines():
        cleaned = strip_ref(ln)
        if cleaned and cleaned not in before_lines and not cleaned.startswith(("### ", "```", "- Page ")):
            added.append(cleaned)
            if len(added) >= limit:
                break
    return added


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


def _normalize_url_for_current_page(url: str) -> str:
    """Normalize scheme, netloc, path (ignoring trailing slash), and query for (CURRENT PAGE) tagging."""
    parsed = urlparse((url or "").strip())
    path = parsed.path.rstrip("/") or "/"
    frag = (parsed.fragment or "").strip()
    keep_frag = frag.rstrip("/") if frag.startswith("/") else ""
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", parsed.query, keep_frag))


def extract_scope_context_map(snapshot: str) -> dict[str, dict[str, str]]:
    """Walk the ARIA YAML indentation tree and attach nearest meaningful container scope per ref."""
    scope_map: dict[str, dict[str, str]] = {}
    if not snapshot:
        return scope_map

    _SCOPE_ROLES = {"dialog", "alertdialog", "form", "row", "listitem", "article", "region", "table", "grid"}
    stack: list[tuple[int, str, str]] = []
    last_heading: str = ""

    for raw_ln in snapshot.splitlines():
        stripped = raw_ln.lstrip(" ")
        if not stripped.startswith("- "):
            continue
        indent = len(raw_ln) - len(stripped)
        while stack and stack[-1][0] >= indent:
            stack.pop()

        m_head = re.match(r'^-\s+heading\s+"([^"]+)"(?:\s+\[level=([1-4])\])?', stripped)
        if m_head:
            last_heading = m_head.group(1).strip()

        m_node = re.match(r'^-\s+([a-zA-Z0-9_-]+)(?:\s+"([^"]*)")?', stripped)
        role = m_node.group(1).lower() if m_node else ""
        name = (m_node.group(2) or "").strip() if m_node else ""

        m_ref = re.search(r"\[ref=([^\]]+)\]", stripped)
        if m_ref:
            ref_id = m_ref.group(1).strip()
            nearest_role = ""
            nearest_name = ""
            for _, s_role, s_name in reversed(stack):
                if s_role in _SCOPE_ROLES:
                    nearest_role = s_role
                    nearest_name = s_name
                    break
            ctx: dict[str, str] = {}
            if nearest_role:
                ctx["container_role"] = nearest_role
                if nearest_name:
                    ctx["container_name"] = nearest_name[:80]
            if last_heading:
                ctx["heading"] = last_heading[:80]
            if ctx:
                scope_map[ref_id] = ctx

        if role in _SCOPE_ROLES:
            stack.append((indent, role, name))
    return scope_map


def serialize_structured_page_context(
    snapshot: str,
    *,
    current_url: str = "",
    page_title: str = "",
    last_change: str = "",
    workflow_goal: str = "",
    delta_lines: Optional[list[str]] = None,
    max_chars: int = 4500,
) -> tuple[str, dict[str, dict[str, str]]]:
    """Serialize ARIA YAML snapshot into priority-budgeted structured sections with (CURRENT PAGE) tagging and scope_context.

    Priority order:
      1. PAGE_STATE header (url, title, active_overlay, last_change)
      2. [DIALOG / MODAL] (100% priority when open; trims background MAIN before truncating modal)
      3. [MAIN CONTENT] (~70% of remaining budget)
      4. [NAVIGATION] (~20% of remaining budget, compact one-liners)
      5. [FOOTER] (collapsed to 'N links omitted' when over budget unless goal mentions footer)
    """
    scope_map = extract_scope_context_map(snapshot)
    raw_lines = (snapshot or "").splitlines()

    detected_title = page_title
    detected_url = current_url
    yaml_lines: list[str] = []
    in_yaml = False
    for ln in raw_lines:
        s = ln.strip()
        if s.startswith("- Page URL:") and not detected_url:
            detected_url = s.split(":", 1)[1].strip()
        elif s.startswith("- Page Title:") and not detected_title:
            detected_title = s.split(":", 1)[1].strip()
        elif s.startswith("```yaml"):
            in_yaml = True
            continue
        elif s == "```" and in_yaml:
            in_yaml = False
            continue
        elif in_yaml or s.startswith("- "):
            yaml_lines.append(ln)

    norm_cur_url = _normalize_url_for_current_page(detected_url) if detected_url else ""

    link_href_by_idx: dict[int, str] = {}
    for idx, ln in enumerate(yaml_lines):
        stripped = ln.lstrip(" ")
        if re.match(r"^-\s+link\b", stripped):
            p_indent = len(ln) - len(stripped)
            for j in range(idx + 1, min(idx + 4, len(yaml_lines))):
                c_stripped = yaml_lines[j].lstrip(" ")
                c_indent = len(yaml_lines[j]) - len(c_stripped)
                if c_indent <= p_indent:
                    break
                if c_stripped.startswith("- /url:"):
                    link_href_by_idx[idx] = c_stripped.split(":", 1)[1].strip().strip('"').strip("'")
                    break

    dialog_lines: list[str] = []
    nav_lines: list[str] = []
    main_lines: list[str] = []
    footer_lines: list[str] = []
    active_overlay = "none"

    has_main_landmark = any(re.match(r"^\s*-\s+main\b", l) for l in yaml_lines)
    has_nav_landmark = any(re.match(r"^\s*-\s+(?:navigation|banner)\b", l) for l in yaml_lines)

    section_stack: list[tuple[int, str]] = []
    seen_first_heading_in_soup = False

    for idx, ln in enumerate(yaml_lines):
        stripped = ln.lstrip(" ")
        if not stripped or stripped.startswith("- /url:"):
            continue
        indent = len(ln) - len(stripped)
        while section_stack and section_stack[-1][0] >= indent:
            section_stack.pop()

        cur_sec = section_stack[-1][1] if section_stack else "main"
        if re.match(r"^-\s+(?:dialog|alertdialog)\b", stripped):
            cur_sec = "dialog"
            section_stack.append((indent, "dialog"))
            m_dlg = re.search(r'"([^"]+)"', stripped)
            if m_dlg and active_overlay == "none":
                active_overlay = m_dlg.group(1).strip()[:80]
            elif active_overlay == "none":
                active_overlay = "dialog"
        elif re.match(r"^-\s+(?:navigation|banner)\b", stripped):
            cur_sec = "nav"
            section_stack.append((indent, "nav"))
        elif re.match(r"^-\s+contentinfo\b", stripped):
            cur_sec = "footer"
            section_stack.append((indent, "footer"))
        elif re.match(r"^-\s+main\b", stripped):
            cur_sec = "main"
            section_stack.append((indent, "main"))
        elif not has_main_landmark and not has_nav_landmark and cur_sec == "main":
            if re.match(r"^-\s+heading\b", stripped):
                seen_first_heading_in_soup = True
            elif not seen_first_heading_in_soup and re.match(r"^-\s+link\b", stripped) and len(nav_lines) < 12:
                cur_sec = "nav"

        clean_ln = re.sub(r"\s*\[cursor=[^\]]+\]", "", stripped).strip()
        if not clean_ln or clean_ln in ("- generic:", "- generic", "- list:", "- listitem:", "- paragraph:"):
            continue

        if idx in link_href_by_idx and norm_cur_url:
            raw_href = link_href_by_idx[idx]
            if raw_href and not raw_href.startswith(("javascript:", "mailto:", "tel:")):
                resolved = urljoin(detected_url, raw_href)
                if _normalize_url_for_current_page(resolved) == norm_cur_url:
                    clean_ln = f"{clean_ln} (CURRENT PAGE)"

        m_ref = re.search(r"\[ref=([^\]]+)\]", clean_ln)
        if m_ref and cur_sec != "nav":
            sc = scope_map.get(m_ref.group(1).strip())
            if sc and re.match(r"^-\s+(?:button|link|textbox|checkbox|radio|combobox|menuitem)\b", clean_ln):
                sc_label = sc.get("container_name") or sc.get("heading") or sc.get("container_role") or ""
                if sc_label and sc_label.lower() not in clean_ln.lower():
                    clean_ln = f"{clean_ln} [in: {sc_label[:40]}]"

        if cur_sec == "dialog":
            dialog_lines.append("  " + clean_ln)
        elif cur_sec == "nav":
            nav_lines.append("  " + clean_ln)
        elif cur_sec == "footer":
            footer_lines.append("  " + clean_ln)
        else:
            main_lines.append("  " + clean_ln)

    header_parts = [
        "PAGE_STATE:",
        f"  url: {detected_url or 'unknown'}",
        f"  title: {detected_title or 'unknown'}",
        f"  active_overlay: {active_overlay}",
        f"  last_change: {(last_change or 'none')[:450]}",
    ]
    header_str = "\n".join(header_parts)
    remaining = max(400, max_chars - len(header_str) - 80)

    def _fit(lines: list[str], budget: int, priority_norms: Optional[set[str]] = None) -> str:
        if not priority_norms:
            out: list[str] = []
            used = 0
            for l in lines:
                if used + len(l) + 1 > budget:
                    if len(lines) > len(out):
                        out.append(f"  ... ({len(lines) - len(out)} more lines omitted)")
                    break
                out.append(l)
                used += len(l) + 1
            return "\n".join(out)
        # Prioritize newly added DOM lines (e.g. new table rows after modal close) so truncation never drops them
        _strip_ref = lambda s: re.sub(r"\s*\[(?:ref|cursor|box|in)=[^\]]+\]|\s*\[in:[^\]]+\]", "", s).strip().lower()
        prio_idx: list[int] = [i for i, l in enumerate(lines) if _strip_ref(l) in priority_norms]
        if not prio_idx:
            return _fit(lines, budget, None)
        chosen: set[int] = set()
        used = 0
        for i in prio_idx:
            l = lines[i]
            if used + len(l) + 1 <= budget:
                chosen.add(i)
                used += len(l) + 1
        for i, l in enumerate(lines):
            if i in chosen:
                continue
            if used + len(l) + 1 > budget:
                break
            chosen.add(i)
            used += len(l) + 1
        out_lines: list[str] = []
        omitted = len(lines) - len(chosen)
        last_i = -1
        for i in sorted(chosen):
            if last_i != -1 and i > last_i + 1:
                out_lines.append("  ...")
            out_lines.append(lines[i])
            last_i = i
        if omitted > 0:
            out_lines.append(f"  ... ({omitted} more lines omitted)")
        return "\n".join(out_lines)

    sections: list[str] = [header_str]

    if dialog_lines:
        dlg_budget = min(remaining, max(1200, int(remaining * 0.65)))
        dlg_body = _fit(dialog_lines, dlg_budget)
        sections.append("[DIALOG / MODAL]\n" + dlg_body)
        remaining = max(200, remaining - len(dlg_body) - 24)

    goal_mentions_footer = "footer" in (workflow_goal or "").lower()
    footer_block = ""
    if footer_lines:
        if goal_mentions_footer:
            f_budget = min(400, max(120, int(remaining * 0.15)))
            footer_block = "[FOOTER]\n" + _fit(footer_lines, f_budget)
            remaining = max(200, remaining - len(footer_block) - 16)
        else:
            footer_link_cnt = sum(1 for l in footer_lines if "- link " in l)
            footer_block = f"[FOOTER]\n  ({footer_link_cnt or len(footer_lines)} links omitted)"
            remaining = max(200, remaining - len(footer_block) - 16)

    delta_norms = (
        {
            re.sub(r"\s*\[(?:ref|cursor|box)=[^\]]+\]", "", dl).strip().lower()
            for dl in delta_lines
            if isinstance(dl, str) and dl.strip()
        }
        if delta_lines
        else None
    )
    nav_budget = max(220, int(remaining * 0.25))
    main_budget = max(300, remaining - nav_budget - 32)
    if main_lines:
        sections.append("[MAIN CONTENT]\n" + _fit(main_lines, main_budget, delta_norms))
    if nav_lines:
        sections.append("[NAVIGATION]\n" + _fit(nav_lines, nav_budget))
    if footer_block:
        sections.append(footer_block)

    return "\n\n".join(sections)[:max_chars], scope_map


@dataclass
class ObservedState:
    """Structured snapshot + lossless interactive control inventory."""

    url: str
    snapshot: str
    controls: list[dict[str, Any]]
    rendered_text: str = ""
    dialog_events: list[dict[str, Any]] = field(default_factory=list)
    scope_context_by_ref: dict[str, dict[str, str]] = field(default_factory=dict)
    input_values: dict[str, str] = field(default_factory=dict)
    validation_messages: dict[str, str] = field(default_factory=dict)
    loading_active: bool = False
    observed_wait_ms: int = 0
    transient_events: list[dict[str, str]] = field(default_factory=list)
    network_busy: bool = False
    pending_requests: int = 0
    page_info: dict[str, int] = field(default_factory=dict)
    select_options: dict[str, Any] = field(default_factory=dict)
    control_states: list[dict[str, Any]] = field(default_factory=list)
    portal_containers: list[dict[str, Any]] = field(default_factory=list)
    http_status: Optional[int] = None
    page_title: str = ""


_ACTIVE_TRANSITION_PHRASE_RE = re.compile(
    r"\b(?:loading(?:\.\.\.)?|please\s+wait|wait\s+for\s+it|processing(?:\.\.\.)?|"
    r"saving(?:\.\.\.)?|submitting(?:\.\.\.)?|fetching(?:\.\.\.)?)\b",
    re.I,
)
_ARIA_BUSY_OR_PROGRESS_RE = re.compile(r"\b(?:progressbar|aria-busy=\"?true\"?|\[busy\])\b", re.I)


def has_active_transition_signals(snapshot: str, clicked_target_name: str = "") -> bool:
    """Detect generic async UI transition signals in an ARIA snapshot."""
    if not snapshot:
        return False
    if _ARIA_BUSY_OR_PROGRESS_RE.search(snapshot):
        return True
    if _ACTIVE_TRANSITION_PHRASE_RE.search(snapshot):
        return True
    if clicked_target_name:
        escaped = re.escape(clicked_target_name.strip())
        if escaped and re.search(rf'"{escaped}"[^\n]*\[disabled\]', snapshot, re.I):
            return True
    return False


def _normalize_snapshot_for_stability(snapshot: str) -> str:
    """Normalize dynamic ref/cursor tokens so consecutive settled snapshots compare equal."""
    return re.sub(r"\s*\[(?:ref|cursor|box)=[^\]]+\]", "", snapshot or "").strip()


class LosslessPerception:
    """Wraps Playwright MCP observation without consuming the agent's action budget."""

    def __init__(self, mcp: Any, start_url: str) -> None:
        self.mcp = mcp
        self.start_url = start_url
        self.total_settle_polls: int = 0
        self._last_transient_events: list[dict[str, str]] = []
        self._last_network_busy: bool = False
        self._last_pending_requests: int = 0
        self._last_page_info: dict[str, int] = {}
        self._last_select_options: dict[str, Any] = {}
        self._last_control_states: list[dict[str, Any]] = []
        self._last_portal_containers: list[dict[str, Any]] = []

    async def settle_post_action_snapshot(
        self,
        initial_state: ObservedState,
        fallback_url: str,
        *,
        clicked_target_name: str = "",
        max_wait_s: float = 6.0,
        poll_interval_s: float = 0.45,
        include_rendered: bool = True,
    ) -> tuple[ObservedState, int]:
        """Poll browser_snapshot only when active transition/loading signals are present until stable (capped at max_wait_s).

        Returns immediately with 0 polls on already-settled pages so fast sites incur zero extra latency.
        """
        needs_settle = has_active_transition_signals(initial_state.snapshot, clicked_target_name)
        if not needs_settle:
            return initial_state, 0

        t0 = asyncio.get_running_loop().time()
        polls = 0
        prev_norm = _normalize_snapshot_for_stability(initial_state.snapshot)
        stable_consecutive = 0
        latest_snap = initial_state.snapshot

        while (asyncio.get_running_loop().time() - t0) < max_wait_s:
            await asyncio.sleep(poll_interval_s)
            polls += 1
            self.total_settle_polls += 1
            try:
                raw_snap = str(
                    await asyncio.wait_for(self.mcp.call_tool("browser_snapshot", {}), timeout=5.0)
                )
            except Exception:
                break
            latest_snap = raw_snap
            cur_norm = _normalize_snapshot_for_stability(raw_snap)
            still_transitioning = has_active_transition_signals(raw_snap, clicked_target_name)
            if not still_transitioning:
                if cur_norm == prev_norm:
                    stable_consecutive += 1
                    if stable_consecutive >= 1:
                        break
                else:
                    stable_consecutive = 0
            else:
                stable_consecutive = 0
            prev_norm = cur_norm

        if polls == 0:
            return initial_state, 0

        settled_state = await self.observe(fallback_url, include_rendered=include_rendered)
        if not settled_state.snapshot and latest_snap:
            settled_state.snapshot = latest_snap
        settled_state.observed_wait_ms = max(
            int(getattr(settled_state, "observed_wait_ms", 0) or 0),
            int((asyncio.get_running_loop().time() - t0) * 1000),
        )
        return settled_state, polls

    async def settle(self, max_settle_checks: int = 2, backoff_s: float = 0.25) -> int:
        """Bounded hydration settle that never deducts from max_actions; returns elapsed ms."""
        if _is_mock_mcp(self.mcp):
            return 0
        check_js = (
            "() => {"
            " const done = document.readyState === 'complete';"
            " const busy = Array.from(document.querySelectorAll("
            "  '[aria-busy=\"true\"], [role=\"progressbar\"], #spinner, .spinner, .loading, [class*=\"spinner\"], [class*=\"loading\"]'"
            " )).some((el) => {"
            "  if (!el || !el.isConnected) return false;"
            "  if (typeof el.checkVisibility === 'function') {"
            "   try { if (!el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return false; } catch (_) {}"
            "  }"
            "  const r = el.getBoundingClientRect();"
            "  return r.width > 0 && r.height > 0;"
            " });"
            " const inflight = (window.__qaInflightMap instanceof Map) ? window.__qaInflightMap.size : 0;"
            " return done && !busy && inflight === 0;"
            "}"
        )
        t0 = asyncio.get_running_loop().time()
        for _ in range(max(1, int(max_settle_checks))):
            try:
                raw = await asyncio.wait_for(
                    self.mcp.call_tool("browser_evaluate", {"function": check_js}),
                    timeout=4.0,
                )
                if "true" in str(raw).lower():
                    return int((asyncio.get_running_loop().time() - t0) * 1000)
            except Exception:
                return int((asyncio.get_running_loop().time() - t0) * 1000)
            await asyncio.sleep(backoff_s)
        return int((asyncio.get_running_loop().time() - t0) * 1000)

    async def capture_rendered_state(self, fallback_url: str) -> str:
        """Capture bounded region-aware rendered page text JSON for downstream IR assertion grounding."""
        if _is_mock_mcp(self.mcp):
            return ""
        script = build_region_aware_rendered_js()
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
        """Extract all visible interactive controls, preserving clickable wrapper metadata for clipped inputs."""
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
        standard_nodes: list[tuple[Any, str, str, str, bool, str, Optional[tuple[str, str]], Optional[tuple[str, str, str]]]] = []
        interactive_generics: list[tuple[Any, str, str, str, bool, str, Optional[tuple[str, str]], Optional[tuple[str, str, str]]]] = []
        named_generics: list[tuple[Any, str, str, str, bool, str, Optional[tuple[str, str]], Optional[tuple[str, str, str]]]] = []
        _CONTAINER_ROLES = {"listitem", "row", "article", "region", "group"}

        def _clean_text(raw: str) -> str:
            return strip_pua_icons(raw or "")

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

        def _has_clickable_descendant(node: Any) -> bool:
            for ch in getattr(node, "children", []) or []:
                ch_role = (getattr(ch, "role", "") or "").strip().lower()
                ch_ref = (getattr(ch, "ref", "") or "").strip()
                if ch_role in INTERACTIVE_ROLES or ch_ref in cursor_pointer_refs or ch_ref in tabindex_refs:
                    return True
                if _has_clickable_descendant(ch):
                    return True
            return False

        def _has_interactive_child_with_name(node: Any, target_name: str) -> bool:
            t_low = target_name.lower()
            for ch in getattr(node, "children", []) or []:
                ch_role = (getattr(ch, "role", "") or "").strip().lower()
                ch_ref = (getattr(ch, "ref", "") or "").strip()
                ch_name = _clean_text(getattr(ch, "effective_name", None) or getattr(ch, "name", "") or "")
                ch_is_clickable = (
                    ch_role in INTERACTIVE_ROLES
                    or ch_ref in cursor_pointer_refs
                    or ch_ref in tabindex_refs
                )
                if ch_is_clickable and ch_name.lower() == t_low:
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

        def _visit(
            node: Any,
            container_anc: Optional[tuple[str, str]] = None,
            clickable_anc: Optional[tuple[str, str, str]] = None,
        ) -> None:
            role = (getattr(node, "role", "") or "").strip().lower()
            attrs = getattr(node, "attributes", None) or {}
            name = _clean_text(
                getattr(node, "effective_name", None)
                or getattr(node, "name", "")
                or attrs.get("aria-label")
                or attrs.get("title")
                or ""
            )
            ref = (getattr(node, "ref", "") or "").strip()
            disabled = bool(getattr(node, "disabled", False))
            raw_url = (getattr(node, "url", None) or "").strip()

            next_anc = container_anc
            if role in _CONTAINER_ROLES:
                anc_txt = _container_anchor(node, _clean_text(name))
                if anc_txt:
                    next_anc = (role, anc_txt)

            next_clickable_anc = clickable_anc
            if role in ("generic", "label") and ref and not disabled:
                is_ptr_wrapper = ref in cursor_pointer_refs or ref in tabindex_refs or role == "label"
                if is_ptr_wrapper:
                    w_name = _generic_label(node) or _clean_text(name)
                    if w_name and len(w_name) <= 80:
                        next_clickable_anc = (ref, role, w_name)

            if role in INTERACTIVE_ROLES and ref:
                if role != "link" or name or raw_url:
                    resolved_url = (
                        urljoin(current_url, raw_url)
                        if raw_url and not raw_url.startswith(("#", "javascript:", "mailto:", "tel:"))
                        else raw_url
                    )
                    wrapper_meta = (
                        clickable_anc
                        if role in ("checkbox", "radio", "switch") and clickable_anc is not None
                        else None
                    )
                    standard_nodes.append(
                        (node, role, name or role, ref, disabled, resolved_url, container_anc, wrapper_meta)
                    )
            elif role == "generic" and ref and not disabled:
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
                if not has_interactivity and _has_clickable_descendant(node):
                    pass
                elif has_interactivity and len(interactive_generics) < 80:
                    g_name = _generic_label(node)
                    if g_name and len(g_name) <= 80 and not _has_interactive_child_with_name(node, g_name):
                        interactive_generics.append((node, "generic", g_name, ref, False, "", container_anc, None))
                elif has_explicit_name and len(named_generics) < 40:
                    g_name = _generic_label(node)
                    if g_name and len(g_name) <= 80 and not _has_interactive_child_with_name(node, g_name):
                        named_generics.append((node, "generic", g_name, ref, False, "", container_anc, None))

            for child in getattr(node, "children", []) or []:
                _visit(child, next_anc, next_clickable_anc)

        for root in parser.parse(snapshot or ""):
            _visit(root)

        raw_nodes = standard_nodes + interactive_generics + named_generics
        role_name_totals: dict[tuple[str, str], int] = {}
        for _, role, name, _, _, _, _, _ in raw_nodes:
            role_name_totals[(role, name)] = role_name_totals.get((role, name), 0) + 1

        role_name_seen: dict[tuple[str, str], int] = {}
        controls: list[dict[str, Any]] = []
        for node, role, name, ref, disabled, resolved_url, container_anc, wrapper_meta in raw_nodes:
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
                "pressed": getattr(node, "pressed", None),
            }
            if wrapper_meta is not None:
                ctrl_entry["click_wrapper_ref"] = wrapper_meta[0]
                ctrl_entry["click_wrapper_role"] = wrapper_meta[1]
                ctrl_entry["click_wrapper_name"] = wrapper_meta[2]
            if container_anc and container_anc[1] and container_anc[1].lower() != name.lower():
                ctrl_entry["container_anchor_text"] = container_anc[1]
                if obs_cnt > 1 or container_anc[0] in ("row", "listitem", "region", "group", "article", "dialog"):
                    ctrl_entry["container"] = {"role": container_anc[0], "anchor": container_anc[1]}
            elif obs_cnt > 1:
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
        """Lightweight read-only DOM probe collecting live input values, validation messages,
        loading indicators, pending network requests, viewport scroll geometry, select options, and transient toasts.
        Returns the backwards-compatible 3-tuple (values, invalid, loading) while caching extended probe state.
        """
        self._last_transient_events = []
        self._last_network_busy = False
        self._last_pending_requests = 0
        self._last_page_info = {}
        self._last_select_options = {}
        self._last_control_states = []
        self._last_portal_containers = []
        if _is_mock_mcp(self.mcp):
            return {}, {}, False

        def _opt_aria_str(val: Any) -> Optional[str]:
            if val is None:
                return None
            if isinstance(val, bool):
                return "true" if val else "false"
            s = str(val).strip()
            return s if s else None

        def _opt_str(val: Any) -> Optional[str]:
            if val is None:
                return None
            s = str(val).strip()
            return s if s else None

        try:
            raw = await asyncio.wait_for(
                self.mcp.call_tool("browser_evaluate", {"function": DOM_PROBE_JS}),
                timeout=4.0,
            )
            parsed = _extract_json_from_mcp_result(raw)
            if not parsed:
                return {}, {}, False

            vals = {str(k): str(v) for k, v in (parsed.get("values") or {}).items() if k}
            invalid = {str(k): str(v) for k, v in (parsed.get("invalid") or {}).items() if k and v}
            loading = bool(parsed.get("loading", False))
            self._last_network_busy = bool(parsed.get("network_busy", False))
            try:
                self._last_pending_requests = int(parsed.get("pending_requests", 0) or 0)
            except (TypeError, ValueError):
                self._last_pending_requests = 0

            raw_pi = parsed.get("page_info")
            if isinstance(raw_pi, dict):
                self._last_page_info = {
                    str(k): int(v)
                    for k, v in raw_pi.items()
                    if isinstance(v, (int, float))
                }

            raw_sel = parsed.get("select_options")
            if isinstance(raw_sel, dict):
                self._last_select_options = raw_sel

            raw_cs = parsed.get("control_states")
            if isinstance(raw_cs, list):
                for item in raw_cs[:200]:
                    if isinstance(item, dict) and item.get("key") and item.get("tag") and item.get("role"):
                        _chk = item.get("checked")
                        try:
                            _ridx = max(0, int(item.get("role_index", 0) or 0))
                        except (TypeError, ValueError):
                            _ridx = 0
                        _ce_raw = item.get("contenteditable", False)
                        _ce = (
                            _ce_raw
                            if isinstance(_ce_raw, bool)
                            else str(_ce_raw).strip().lower() in ("true", "1", "yes")
                        )
                        self._last_control_states.append({
                            "key": str(item.get("key")),
                            "tag": str(item.get("tag")),
                            "input_type": str(item.get("input_type") or ""),
                            "role": str(item.get("role")),
                            "accessible_name": str(item.get("accessible_name") or ""),
                            "dom_value": str(item.get("dom_value") or ""),
                            "selected_label": str(item.get("selected_label") or ""),
                            "checked": _chk if isinstance(_chk, bool) else None,
                            "disabled": bool(item.get("disabled", False)),
                            "visible": bool(item.get("visible", True)),
                            "container_role": str(item.get("container_role") or ""),
                            "container_name": str(item.get("container_name") or ""),
                            "role_index": _ridx,
                            "aria_checked": _opt_aria_str(item.get("aria_checked")),
                            "aria_selected": _opt_aria_str(item.get("aria_selected")),
                            "aria_expanded": _opt_aria_str(item.get("aria_expanded")),
                            "aria_pressed": _opt_aria_str(item.get("aria_pressed")),
                            "aria_invalid": _opt_aria_str(item.get("aria_invalid")),
                            "aria_valuetext": _opt_str(item.get("aria_valuetext")),
                            "contenteditable": bool(_ce),
                            "portal_trigger_key": _opt_str(item.get("portal_trigger_key")),
                            "portal_role": _opt_str(item.get("portal_role")),
                        })

            raw_portals = parsed.get("portal_containers")
            if isinstance(raw_portals, list):
                for p_item in raw_portals[:10]:
                    if isinstance(p_item, dict):
                        sample_raw = p_item.get("sample_items")
                        samples = (
                            [str(x)[:120] for x in sample_raw[:12] if x is not None and str(x).strip()]
                            if isinstance(sample_raw, list)
                            else []
                        )
                        try:
                            item_cnt = max(0, int(p_item.get("item_count", len(samples)) or 0))
                        except (TypeError, ValueError):
                            item_cnt = len(samples)
                        self._last_portal_containers.append({
                            "role": str(p_item.get("role") or ""),
                            "name": str(p_item.get("name") or ""),
                            "trigger_name": str(p_item.get("trigger_name") or ""),
                            "item_count": item_cnt,
                            "sample_items": samples,
                        })

            raw_toasts = parsed.get("transient_events") or []
            if isinstance(raw_toasts, list):
                for item in raw_toasts:
                    if isinstance(item, dict):
                        txt = str(item.get("text") or "").strip()
                        if 3 <= len(txt) <= 200:
                            self._last_transient_events.append({
                                "role": str(item.get("role") or "status"),
                                "text": txt,
                            })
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
        """Dialog-first observation: capture AX snapshot and clear any native dialogs BEFORE running JS settle."""
        dialog_events: list[dict[str, Any]] = []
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
        http_status = extract_http_status(snapshot)
        page_title = extract_page_title(snapshot)
        controls = self.parse_controls(snapshot, url)

        # Short-circuit hydration polling immediately on fatal HTTP/browser error landing pages
        if is_fatal_landing_error(url, http_status, page_title, controls):
            return ObservedState(
                url=url,
                snapshot=snapshot,
                controls=controls,
                rendered_text="",
                dialog_events=dialog_events,
                http_status=http_status,
                page_title=page_title,
            )

        # Cold-boot / SPA transition path: run quick settle + poll when 0 interactive controls are mounted
        if not controls and not _is_mock_mcp(self.mcp):
            await self.settle(max_settle_checks=1)
            elapsed = 0.0
            poll_interval = 1.0
            while elapsed < max_hydration_wait_s:
                await asyncio.sleep(poll_interval)
                elapsed += poll_interval
                snapshot = str(await self.mcp.call_tool("browser_snapshot", {}))
                url = extract_page_url(snapshot, fallback_url)
                http_status = extract_http_status(snapshot)
                page_title = extract_page_title(snapshot)
                controls = self.parse_controls(snapshot, url)
                if controls or is_fatal_landing_error(url, http_status, page_title, controls):
                    break

        rendered = await self.capture_rendered_state(url) if include_rendered else ""
        input_vals, invalid_msgs, loading_active = (
            await self.capture_input_probe() if include_rendered else ({}, {}, False)
        )
        transient_events = list(self._last_transient_events) if include_rendered else []
        network_busy = self._last_network_busy if include_rendered else False
        pending_requests = self._last_pending_requests if include_rendered else 0
        page_info = dict(self._last_page_info) if include_rendered else {}
        select_options = dict(self._last_select_options) if include_rendered else {}
        control_states = list(self._last_control_states) if include_rendered else []
        portal_containers = list(self._last_portal_containers) if include_rendered else []

        # Attach inline <select> option previews onto matching combobox controls
        if select_options and controls:
            sel_by_low = {k.strip().lower(): v for k, v in select_options.items()}
            for ctrl in controls:
                if ctrl.get("role") != "combobox":
                    continue
                c_low = str(ctrl.get("name") or "").strip().lower()
                opt_info = sel_by_low.get(c_low)
                if opt_info is None and len(sel_by_low) == 1:
                    opt_info = next(iter(sel_by_low.values()))
                if isinstance(opt_info, dict) and opt_info.get("first_options"):
                    ctrl["options"] = [
                        o.get("text") or o.get("value")
                        for o in opt_info["first_options"][:6]
                        if isinstance(o, dict) and (o.get("text") or o.get("value"))
                    ]

        if transient_events:
            rendered = f"{rendered}\n__QA_TRANSIENT_EVENTS__:{json.dumps(transient_events)}".strip()

        return ObservedState(
            url=url,
            snapshot=snapshot,
            controls=controls,
            rendered_text=rendered,
            dialog_events=dialog_events,
            input_values=input_vals,
            validation_messages=invalid_msgs,
            loading_active=loading_active,
            transient_events=transient_events,
            network_busy=network_busy,
            pending_requests=pending_requests,
            page_info=page_info,
            select_options=select_options,
            control_states=control_states,
            portal_containers=portal_containers,
            http_status=http_status,
            page_title=page_title,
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
                # Strip Private-Use-Area icon glyphs from generated locator strings so icon fonts never break locators
                if re.search(r"[\ue000-\uf8ff]|\\u[eEfF][0-9a-fA-F]{3}", text):
                    text = re.sub(r"[\ue000-\uf8ff]+|\\u[eEfF][0-9a-fA-F]{3}", "", text)
                    text = re.sub(r"(['\"])\s+", r"\1", text)
                    text = re.sub(r",\s*exact:\s*true", "", text)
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

    async def select_hittable_duplicate_index(
        self,
        canonical_expr: str,
        count: int,
        *,
        role: str = "",
        name: str = "",
    ) -> Optional[int]:
        """Among duplicate controls (including non-ARIA `generic` text controls), scroll off-screen candidates into view
        and prefer the first visible, pointer-hittable non-obscured index via `elementFromPoint`."""
        if _is_mock_mcp(self.mcp):
            return None
        from utils.locator_resolver import choose_preferred_duplicate_index

        probe_expr = canonical_expr
        if (not probe_expr or str(role).strip().lower() in ("generic", "text", "label", "")) and name:
            probe_expr = f"getByText({json.dumps(name.strip())}, {{ exact: true }})"
        if not probe_expr:
            return None

        max_probe = min(max(int(count or 0), 8), 12)
        code = (
            f"async (page) => {{ "
            f"const loc = page.{probe_expr}; "
            f"const out = await loc.evaluateAll((els) => els.slice(0, {max_probe}).map((el, i) => {{ "
            f"  const cs = window.getComputedStyle(el); "
            f"  if (!cs || cs.display === 'none' || cs.visibility === 'hidden' || cs.pointerEvents === 'none' || parseFloat(cs.opacity || '1') <= 0.01) "
            f"    return {{ index: i, visible: false, pointer_hittable: false, occluded: true }}; "
            f"  let r = el.getBoundingClientRect(); "
            f"  if (!r || r.width < 2 || r.height < 2) return {{ index: i, visible: false, pointer_hittable: false, occluded: true }}; "
            f"  const vw = window.innerWidth || 1280, vh = window.innerHeight || 720; "
            f"  if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) {{ "
            f"    try {{ el.scrollIntoView({{ block: 'center', inline: 'center' }}); }} catch (_) {{}} "
            f"    r = el.getBoundingClientRect(); "
            f"  }} "
            f"  const cx = r.left + r.width / 2, cy = r.top + r.height / 2; "
            f"  const hit = document.elementFromPoint(cx, cy); "
            f"  const hittable = Boolean(hit && (hit === el || el.contains(hit))); "
            f"  return {{ index: i, visible: true, pointer_hittable: hittable, occluded: !hittable }}; "
            f"}})); "
            f"return JSON.stringify(out); }}"
        )
        try:
            raw = await asyncio.wait_for(
                self.mcp.call_tool("browser_run_code_unsafe", {"code": code}),
                timeout=5.0,
            )
            txt = str(raw or "")
            if "### Result" in txt:
                txt = txt.split("### Result", 1)[-1].split("### Ran", 1)[0].strip()
            if txt.startswith('"') and txt.endswith('"'):
                txt = json.loads(txt)
            candidates = json.loads(txt) if isinstance(txt, str) else txt
            if isinstance(candidates, list) and candidates:
                hittable = [c for c in candidates if isinstance(c, dict) and c.get("visible") and c.get("pointer_hittable")]
                if hittable:
                    return choose_preferred_duplicate_index(candidates, fallback_index=0)
        except Exception:
            pass
        return None

    async def _is_locator_pointer_hittable(self, canonical_expr: str) -> Optional[bool]:
        """Check via elementFromPoint whether a single-match locator is unobstructed (not covered by an open overlay)."""
        if not canonical_expr or _is_mock_mcp(self.mcp):
            return None
        code = (
            f"async (page) => {{ "
            f"const loc = page.{canonical_expr}; "
            f"const out = await loc.evaluateAll((els) => {{ "
            f"  const el = els[0]; if (!el) return false; "
            f"  const r = el.getBoundingClientRect(); if (!r || r.width < 2 || r.height < 2) return false; "
            f"  const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); "
            f"  return Boolean(hit && (hit === el || el.contains(hit))); "
            f"}}); return Boolean(out); }}"
        )
        try:
            raw = await asyncio.wait_for(
                self.mcp.call_tool("browser_run_code_unsafe", {"code": code}),
                timeout=4.0,
            )
            txt = str(raw or "").lower()
            if "### result" in txt:
                txt = txt.split("### result", 1)[-1].split("### ran", 1)[0].strip()
            if "false" in txt:
                return False
            if "true" in txt:
                return True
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

            if tgt_role in ("generic", "label") and real_name:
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
                    if cnt is not None and cnt > 1 and cand_method == "getByText":
                        h_idx = await self.select_hittable_duplicate_index(
                            canonical,
                            cnt,
                            role=tgt_role,
                            name=real_name,
                        )
                        if h_idx is not None:
                            target["hittable_nth_index"] = h_idx
                            target["observed_index"] = h_idx
            target["captured_locator_verified"] = False
            target["captured_locator_count"] = None
            return False

        base = strip_trailing_index(parsed)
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

        canonical = serialize_parsed_locator(base, include_index=False)
        cnt = await self.verify_locator_uniqueness(canonical)
        if cnt == 1:
            # If browser_generate_locator scoped to a background `navigation` landmark while an overlay/modal is open,
            # verify pointer hittability so we never bind to an occluded background nav link.
            if re.search(r"getByRole\(\s*['\"]navigation['\"]", canonical) and getattr(self, "_last_portal_containers", None):
                hittable_ok = await self._is_locator_pointer_hittable(canonical)
                if hittable_ok is False:
                    target["captured_locator_verified"] = False
                    target["captured_locator_count"] = None
                    return False
            target["captured_locator"] = canonical
            target["captured_locator_count"] = 1
            target["captured_locator_verified"] = True
            return True

        if cnt is not None and cnt > 1:
            if c_role and c_anchor:
                scoped = attach_narrow_container(base, c_role, c_anchor)
                if scoped is not None:
                    scoped_canonical = serialize_parsed_locator(scoped, include_index=False)
                    scnt = await self.verify_locator_uniqueness(scoped_canonical)
                    if scnt == 1:
                        target["captured_locator"] = scoped_canonical
                        target["captured_locator_count"] = 1
                        target["captured_locator_verified"] = True
                        return True
            h_idx = await self.select_hittable_duplicate_index(
                canonical,
                cnt,
                role=str(target.get("role") or ""),
                name=str(target.get("name") or ""),
            )
            if h_idx is not None:
                target["hittable_nth_index"] = h_idx
                target["observed_index"] = h_idx
        target["captured_locator_verified"] = False
        target["captured_locator_count"] = cnt
        return False

    async def _reverify_visible_fallback_locator(
        self,
        target: dict[str, Any],
        *,
        wrapper_ref: str = "",
        visible_text: str = "",
    ) -> None:
        """Re-ground target's Playwright locator onto the visible clickable wrapper/label so replay passes."""
        label_name = (visible_text or target.get("click_wrapper_name") or target.get("name") or "").strip()
        wrapper_target: dict[str, Any] = {
            "ref": wrapper_ref,
            "role": "generic",
            "name": label_name,
            "container": target.get("container"),
            "container_anchor_text": target.get("container_anchor_text", ""),
        }
        verified = await self.capture_and_verify_locator(wrapper_target)
        if verified and wrapper_target.get("captured_locator"):
            if wrapper_ref:
                target["ref"] = wrapper_ref
            target["playwright_locator"] = wrapper_target.get("playwright_locator") or wrapper_target["captured_locator"]
            target["captured_locator"] = wrapper_target["captured_locator"]
            target["captured_locator_count"] = wrapper_target.get("captured_locator_count", 1)
            target["captured_locator_verified"] = True

    async def diagnose_stall(self, target: Optional[dict[str, Any]] = None) -> str:
        """Inspect live DOM for open overlays/popovers or elementFromPoint occlusion after a stall."""
        if _is_mock_mcp(self.mcp):
            return ""
        tgt = target or {}
        try:
            raw = await asyncio.wait_for(
                self.mcp.call_tool(
                    "browser_evaluate",
                    {
                        "function": build_occlusion_and_overlay_diagnostic_js(
                            str(tgt.get("role") or ""),
                            str(tgt.get("name") or ""),
                        )
                    },
                ),
                timeout=4.0,
            )
            parsed = _extract_json_from_mcp_result(raw) or {}
        except Exception:
            return ""
        hints: list[str] = []
        overlays = parsed.get("open_overlays") or []
        if overlays:
            ov0 = overlays[0] if isinstance(overlays[0], dict) else {}
            ov_desc = f"{ov0.get('role', 'overlay')}: {ov0.get('label', '')!r}"
            hints.append(
                f"Active overlay/popover detected ({ov_desc}); select an option inside it, click Apply/Confirm, or press Escape to dismiss it."
            )
        if parsed.get("occluded") and parsed.get("covered_by"):
            hints.append(
                f"Target click point is covered by {parsed['covered_by']} (elementFromPoint); scroll into view or dismiss the covering element."
            )
        return " ".join(hints)

    @staticmethod
    def _find_matching_input_value(input_values: dict[str, str], target_name: str) -> Optional[str]:
        """Lookup a field's current live value in input_values by case-insensitive label match."""
        if not input_values or not target_name:
            return None
        t_low = target_name.strip().lower()
        for k, v in input_values.items():
            k_low = k.strip().lower()
            if k_low == t_low or t_low in k_low or k_low in t_low:
                return v
        return None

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
        scroll_direction: str = "down",
        scroll_amount: int = 600,
        before_state: Optional[ObservedState] = None,
    ) -> tuple[ObservedState, bool]:
        """Dispatch an allowed MCP action with occlusion/wrapper fallbacks, input readback, and network settling."""
        if before_state is None:
            before_state = await self.observe(current_url, include_rendered=True)

        if action in ("click", "hover", "type", "select") and not target.get("captured_locator_verified"):
            await self.capture_and_verify_locator(target)

        explicit_dialogs: list[dict[str, Any]] = []
        used_click_fallback = False
        scroll_moved = False
        mock_mode = _is_mock_mcp(self.mcp)

        if action == "navigate_back":
            await self.mcp.call_tool("browser_navigate_back", {})
        elif action == "press_key":
            await self.mcp.call_tool("browser_press_key", {"key": key or "Escape"})
        elif action == "scroll":
            clamped_amt = max(150, min(2000, int(scroll_amount or 600)))
            raw_scroll = await self.mcp.call_tool(
                "browser_evaluate",
                {"function": build_scroll_js(scroll_direction or "down", clamped_amt)},
            )
            parsed_scroll = _extract_json_from_mcp_result(raw_scroll) or {}
            scroll_moved = bool(parsed_scroll.get("scrolled", False))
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
            wrapper_ref = str(target.get("click_wrapper_ref") or "").strip()
            wrapper_name = str(target.get("click_wrapper_name") or target.get("name") or "")
            try:
                await self.mcp.call_tool(
                    "browser_click",
                    {"target": target["ref"], "element": target.get("name", "")},
                )
            except Exception as click_exc:
                # Fallback 1: Click enclosing [cursor=pointer] / <label> wrapper for clipped checkboxes/radios
                recovered = False
                if wrapper_ref and wrapper_ref != str(target.get("ref") or ""):
                    try:
                        await self.mcp.call_tool(
                            "browser_click",
                            {"target": wrapper_ref, "element": wrapper_name},
                        )
                        recovered = True
                        used_click_fallback = True
                        await self._reverify_visible_fallback_locator(
                            target,
                            wrapper_ref=wrapper_ref,
                            visible_text=wrapper_name,
                        )
                    except Exception:
                        recovered = False

                # Fallback 2: Occlusion-aware visible label/ancestor JS click
                if not recovered and not mock_mode:
                    try:
                        fb_js = build_occluded_click_fallback_js(
                            str(target.get("role") or ""),
                            str(target.get("name") or ""),
                            str(target.get("container_anchor_text") or ""),
                        )
                        fb_raw = await asyncio.wait_for(
                            self.mcp.call_tool("browser_evaluate", {"function": fb_js}),
                            timeout=5.0,
                        )
                        fb_res = _extract_json_from_mcp_result(fb_raw) or {}
                        if fb_res.get("clicked"):
                            recovered = True
                            used_click_fallback = True
                            await self._reverify_visible_fallback_locator(
                                target,
                                wrapper_ref=wrapper_ref,
                                visible_text=str(fb_res.get("text") or wrapper_name),
                            )
                    except Exception:
                        recovered = False

                if not recovered:
                    raise click_exc
        elif action == "hover":
            await self.mcp.call_tool(
                "browser_hover",
                {"target": target["ref"], "element": target.get("name", "")},
            )
        elif action == "type":
            raw_input = text
            if literal_text and not _ENV_PLACEHOLDER_RE.search(literal_text) and _ENV_PLACEHOLDER_RE.search(raw_input or ""):
                # Prefer explicit env var when set; fall back to literal_text only if env var is unset AND literal_text was explicitly supplied
                m_env = _ENV_PLACEHOLDER_RE.fullmatch((raw_input or "").strip())
                if m_env and os.environ.get(m_env.group(1)):
                    actual_text, _secret_map = resolve_action_secrets(raw_input)
                elif m_env:
                    actual_text = literal_text
                    _secret_map = {}
                else:
                    actual_text, _secret_map = resolve_action_secrets(raw_input)
            else:
                actual_text, _secret_map = resolve_action_secrets(raw_input)

            t_name = str(target.get("name") or "")
            # Clear pre-existing non-empty value via React/Vue-safe native setter before typing
            if not mock_mode and actual_text:
                existing_val = self._find_matching_input_value(before_state.input_values, t_name)
                if existing_val and existing_val != "[FILLED]":
                    try:
                        await asyncio.wait_for(
                            self.mcp.call_tool(
                                "browser_evaluate",
                                {"function": build_clear_and_set_input_js(t_name, "", clear_only=True)},
                            ),
                            timeout=4.0,
                        )
                    except Exception:
                        pass

            await self.mcp.call_tool(
                "browser_type",
                {
                    "target": target["ref"],
                    "element": t_name,
                    "text": actual_text,
                    "submit": submit,
                },
            )
        elif action == "select":
            option_value, _sel_secret_map = resolve_action_secrets(option_value)
            t_name_sel = str(target.get("name") or "")
            t_role_sel = str(target.get("role") or "").strip().lower()
            sel_opts_map = getattr(before_state, "select_options", None) or {}
            sel_keys_low = {str(k).strip().lower() for k in sel_opts_map.keys()}
            is_confirmed_native_select = bool(
                mock_mode
                or (
                    t_role_sel == "combobox"
                    and (
                        bool(target.get("options"))
                        or (t_name_sel.strip().lower() in sel_keys_low)
                        or (not t_name_sel.strip() and len(sel_keys_low) == 1)
                    )
                )
            )
            if is_confirmed_native_select:
                try:
                    await self.mcp.call_tool(
                        "browser_select_option",
                        {
                            "target": target["ref"],
                            "element": t_name_sel,
                            "values": [option_value],
                        },
                    )
                except Exception as sel_exc:
                    if mock_mode:
                        raise sel_exc
                    # Fallback: ARIA combobox / custom dropdown selection
                    sel_raw = await asyncio.wait_for(
                        self.mcp.call_tool(
                            "browser_evaluate",
                            {"function": build_aria_select_js(t_name_sel, option_value)},
                        ),
                        timeout=5.0,
                    )
                    sel_res = _extract_json_from_mcp_result(sel_raw) or {}
                    if not sel_res.get("ok"):
                        avail = sel_res.get("available_options")
                        if avail:
                            raise RuntimeError(
                                f"{sel_exc} | Available dropdown options: {', '.join(str(x) for x in avail[:8])}"
                            ) from sel_exc
                        raise sel_exc
            else:
                # Non-<select> custom ARIA popover/dropdown: click trigger -> wait for overlay -> click matching item
                click_err = ""
                if target.get("ref"):
                    try:
                        await self.mcp.call_tool(
                            "browser_click",
                            {"target": target["ref"], "element": t_name_sel},
                        )
                    except Exception as click_exc:
                        click_err = str(click_exc)
                    await self.settle(max_settle_checks=1)
                pop_raw = await asyncio.wait_for(
                    self.mcp.call_tool(
                        "browser_evaluate",
                        {"function": build_custom_popover_select_js(t_name_sel, option_value)},
                    ),
                    timeout=5.0,
                )
                pop_res = _extract_json_from_mcp_result(pop_raw) or {}
                if not pop_res.get("ok"):
                    # Secondary attempt via build_aria_select_js for native <select> missed by label matching
                    sel_raw = await asyncio.wait_for(
                        self.mcp.call_tool(
                            "browser_evaluate",
                            {"function": build_aria_select_js(t_name_sel, option_value)},
                        ),
                        timeout=5.0,
                    )
                    sel_res = _extract_json_from_mcp_result(sel_raw) or {}
                    if not sel_res.get("ok"):
                        avail = pop_res.get("available_options") or sel_res.get("available_options")
                        reason = pop_res.get("reason") or sel_res.get("reason") or "custom_popover_select_failed"
                        if avail:
                            raise RuntimeError(
                                f"Custom ARIA popover selection failed ({reason}) for '{t_name_sel}'='{option_value}' | Available options: {', '.join(str(x) for x in avail[:8])}"
                            )
                        raise RuntimeError(
                            f"Custom ARIA popover selection failed ({reason}) for '{t_name_sel}'='{option_value}'"
                        )

        await asyncio.sleep(0.25)
        after_state = await self.observe(current_url, include_rendered=True)

        # Post-type concatenation readback self-heal (ported from browser-use default_action_watchdog)
        if action == "type" and not mock_mode:
            t_name = str(target.get("name") or "")
            is_pwd = bool(re.search(r"\bpass(?:word|code)?\b", t_name, re.I))
            expected_val = literal_text or text
            if expected_val and not is_pwd and not expected_val.startswith("${ENV:"):
                actual_val = self._find_matching_input_value(after_state.input_values, t_name)
                if (
                    isinstance(actual_val, str)
                    and actual_val != expected_val
                    and len(actual_val) > len(expected_val)
                    and (actual_val.endswith(expected_val) or actual_val.startswith(expected_val))
                ):
                    try:
                        await asyncio.wait_for(
                            self.mcp.call_tool(
                                "browser_evaluate",
                                {"function": build_clear_and_set_input_js(t_name, expected_val, clear_only=False)},
                            ),
                            timeout=4.0,
                        )
                        await asyncio.sleep(0.15)
                        after_state = await self.observe(current_url, include_rendered=True)
                    except Exception:
                        pass

        # Post-click toggle verification for custom React checkboxes/radios that did not toggle
        if (
            action == "click"
            and not mock_mode
            and not used_click_fallback
            and str(target.get("role") or "").lower() in ("checkbox", "radio", "switch")
            and after_state.snapshot == before_state.snapshot
            and after_state.input_values == before_state.input_values
        ):
            wrapper_ref = str(target.get("click_wrapper_ref") or "").strip()
            wrapper_name = str(target.get("click_wrapper_name") or target.get("name") or "")
            toggled_retry = False
            if wrapper_ref and wrapper_ref != str(target.get("ref") or ""):
                try:
                    await self.mcp.call_tool(
                        "browser_click",
                        {"target": wrapper_ref, "element": wrapper_name},
                    )
                    toggled_retry = True
                    await self._reverify_visible_fallback_locator(
                        target,
                        wrapper_ref=wrapper_ref,
                        visible_text=wrapper_name,
                    )
                except Exception:
                    toggled_retry = False
            if not toggled_retry:
                try:
                    fb_raw = await asyncio.wait_for(
                        self.mcp.call_tool(
                            "browser_evaluate",
                            {
                                "function": build_occluded_click_fallback_js(
                                    str(target.get("role") or ""),
                                    str(target.get("name") or ""),
                                    str(target.get("container_anchor_text") or ""),
                                )
                            },
                        ),
                        timeout=4.0,
                    )
                    fb_res = _extract_json_from_mcp_result(fb_raw) or {}
                    toggled_retry = bool(fb_res.get("clicked"))
                except Exception:
                    toggled_retry = False
            if toggled_retry:
                await asyncio.sleep(0.2)
                after_state = await self.observe(current_url, include_rendered=True)

        # Dynamic DOM settle & loading-state respect: poll when ARIA transition/loading signals are active (zero latency when already settled)
        if action in ("click", "type", "press_key", "select", "handle_dialog") and not mock_mode:
            after_state, _ = await self.settle_post_action_snapshot(
                after_state,
                current_url,
                clicked_target_name=str(target.get("name") or "") if action == "click" else "",
                max_wait_s=6.0,
                poll_interval_s=0.45,
                include_rendered=True,
            )

        # Extended async settle if SPA spinner or in-flight fetch/XHR still active past initial 6s poll
        if (
            action in ("click", "type", "press_key", "select", "handle_dialog")
            and (after_state.loading_active or after_state.network_busy)
            and not mock_mode
        ):
            wait_t0 = asyncio.get_running_loop().time()
            waited_s = 0.0
            while (after_state.loading_active or after_state.network_busy) and waited_s < 18.0:
                try:
                    await asyncio.wait_for(
                        self.mcp.call_tool("browser_wait_for", {"time": 1.2}),
                        timeout=4.0,
                    )
                except Exception:
                    await asyncio.sleep(1.2)
                waited_s += 1.2
                _, _, still_loading = await self.capture_input_probe()
                still_net = self._last_network_busy
                if not still_loading and not still_net:
                    after_state = await self.observe(current_url, include_rendered=True)
                    break
                after_state.loading_active = still_loading
                after_state.network_busy = still_net
            else:
                after_state = await self.observe(current_url, include_rendered=True)
            after_state.observed_wait_ms = max(
                int(waited_s * 1000),
                int((asyncio.get_running_loop().time() - wait_t0) * 1000),
            )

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
            or scroll_moved
        )
        return after_state, non_empty

    async def execute_fill_form(
        self,
        entries: list[dict[str, Any]],
        current_url: str,
        *,
        before_state: Optional[ObservedState] = None,
    ) -> tuple[ObservedState, bool]:
        """Execute a grounded form fill batch via MCP browser_fill_form (with deterministic sequential fallback)."""
        if before_state is None:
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
            resolved_val, _ = resolve_action_secrets(str(item["literal_value"]))
            mcp_fields.append({
                "target": str(tgt["ref"]),
                "name": str(tgt.get("name") or ftype),
                "type": ftype,
                "value": str(resolved_val),
            })

        try:
            await self.mcp.call_tool("browser_fill_form", {"fields": mcp_fields})
        except Exception:
            for item, mf in zip(entries, mcp_fields):
                tgt = item["target"]
                ftype = mf["type"]
                if ftype == "combobox":
                    try:
                        await self.mcp.call_tool(
                            "browser_select_option",
                            {"target": tgt["ref"], "element": tgt.get("name", ""), "values": [mf["value"]]},
                        )
                    except Exception:
                        if not _is_mock_mcp(self.mcp):
                            await self.mcp.call_tool(
                                "browser_evaluate",
                                {"function": build_aria_select_js(str(tgt.get("name") or ""), mf["value"])},
                            )
                        else:
                            raise
                elif ftype in ("checkbox", "radio"):
                    wrapper_ref = str(tgt.get("click_wrapper_ref") or "").strip()
                    try:
                        await self.mcp.call_tool(
                            "browser_click",
                            {"target": tgt["ref"], "element": tgt.get("name", "")},
                        )
                    except Exception:
                        if wrapper_ref and wrapper_ref != str(tgt.get("ref") or ""):
                            await self.mcp.call_tool(
                                "browser_click",
                                {"target": wrapper_ref, "element": str(tgt.get("click_wrapper_name") or tgt.get("name") or "")},
                            )
                            await self._reverify_visible_fallback_locator(tgt, wrapper_ref=wrapper_ref)
                        else:
                            raise
                else:
                    await self.mcp.call_tool(
                        "browser_type",
                        {"target": tgt["ref"], "element": tgt.get("name", ""), "text": mf["value"], "submit": False},
                    )

        await asyncio.sleep(0.25)
        after_state = await self.observe(current_url, include_rendered=True)
        if not _is_mock_mcp(self.mcp):
            after_state, _ = await self.settle_post_action_snapshot(
                after_state,
                current_url,
                max_wait_s=6.0,
                poll_interval_s=0.45,
                include_rendered=True,
            )
        if (after_state.loading_active or after_state.network_busy) and not _is_mock_mcp(self.mcp):
            wait_t0 = asyncio.get_running_loop().time()
            waited_s = 0.0
            while (after_state.loading_active or after_state.network_busy) and waited_s < 18.0:
                try:
                    await asyncio.wait_for(
                        self.mcp.call_tool("browser_wait_for", {"time": 1.2}),
                        timeout=4.0,
                    )
                except Exception:
                    await asyncio.sleep(1.2)
                waited_s += 1.2
                _, _, still_loading = await self.capture_input_probe()
                still_net = self._last_network_busy
                if not still_loading and not still_net:
                    after_state = await self.observe(current_url, include_rendered=True)
                    break
                after_state.loading_active = still_loading
                after_state.network_busy = still_net
            else:
                after_state = await self.observe(current_url, include_rendered=True)
            after_state.observed_wait_ms = max(
                int(waited_s * 1000),
                int((asyncio.get_running_loop().time() - wait_t0) * 1000),
            )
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