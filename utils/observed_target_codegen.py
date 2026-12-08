"""Disambiguate duplicated observed controls using trace-grounded occurrence indices."""
import json
import logging
import re

_logger = logging.getLogger(__name__)


def aggregate_observed_evidence(
    raw_loc_list: list[dict] = None,
    scenario: dict = None,
    workflow_observations: dict = None,
    compact_trace: dict = None,
) -> list[dict]:
    """Collect all observed semantic roles and names across multi-page workflows.

    Aggregates evidence from:
    1. Initial page locators (raw_loc_list)
    2. Multi-state snapshots (scenario['multi_state_snapshots'])
    3. Live workflow actions (compact_trace['actions'] and workflow_observations['actions'])
    4. Evaluated DOM controls (before_rendered, after_rendered, initial_rendered, decision_states)
    5. AX tree snapshots (before_snapshot, after_snapshot, decision_states)
    """
    rows = []
    seen = set()

    def add(role, name):
        if not isinstance(role, str) or not isinstance(name, str):
            return
        role = role.strip()
        name = name.strip()
        if not role or not name:
            return
        key = (role, name)
        if key not in seen:
            seen.add(key)
            rows.append({"role": role, "name": name})

    def parse_rendered_str(rendered_str):
        if not isinstance(rendered_str, str):
            return
        idx = rendered_str.find("### Result")
        payload = rendered_str[idx + len("### Result"):].strip() if idx != -1 else rendered_str.strip()
        try:
            data = json.JSONDecoder().raw_decode(payload)[0]
        except Exception:
            try:
                data = json.loads(payload)
            except Exception:
                return
        if isinstance(data, dict):
            for c in data.get("controls", []):
                if not isinstance(c, dict):
                    continue
                role = c.get("role")
                for field in ("text", "ariaLabel", "title", "textContent", "label", "placeholder"):
                    val = c.get(field)
                    if isinstance(val, str) and val.strip():
                        add(role, val)

    def parse_ax_snapshot(snapshot_str):
        if not isinstance(snapshot_str, str) or not snapshot_str.strip():
            return
        try:
            from agents.flow_explorer import AXTreeParser
            parser = AXTreeParser()
            nodes = parser.parse(snapshot_str)

            def walk(node):
                eff_name = getattr(node, "effective_name", "")
                if eff_name:
                    add(node.role, eff_name)
                direct_name = getattr(node, "name", "") or getattr(node, "inline_text", "") or getattr(node, "value", "")
                if direct_name and direct_name != eff_name:
                    add(node.role, direct_name)
                if getattr(node, "role", "") in ("button", "link", "menuitem", "tab", "row", "listitem"):
                    child_texts = []
                    for child in getattr(node, "children", []):
                        c_text = getattr(child, "effective_name", "") or getattr(child, "name", "") or getattr(child, "inline_text", "")
                        if c_text:
                            child_texts.append(c_text.strip())
                    if child_texts:
                        combined = " ".join(child_texts).strip()
                        if combined:
                            add(node.role, combined)
                for child in getattr(node, "children", []):
                    walk(child)

            for root in nodes:
                walk(root)
        except Exception as exc:
            _logger.warning("parse_ax_snapshot failed: %s", exc)

    for item in (raw_loc_list or []):
        if isinstance(item, dict):
            add(item.get("role"), item.get("name"))

    if compact_trace:
        for baseline in compact_trace.get("observed_baseline", []):
            if isinstance(baseline, dict):
                add(baseline.get("role"), baseline.get("name"))
        for act in compact_trace.get("actions", []):
            if isinstance(act, dict):
                tgt = act.get("target")
                if isinstance(tgt, dict):
                    add(tgt.get("role"), tgt.get("name"))
                    if tgt.get("dom_text"):
                        add(tgt.get("role"), tgt.get("dom_text"))
                for h in act.get("observed_primary_headings", []):
                    if isinstance(h, dict):
                        add(h.get("role"), h.get("name"))

    if workflow_observations:
        parse_rendered_str(workflow_observations.get("initial_rendered", ""))
        parse_ax_snapshot(workflow_observations.get("initial_snapshot", ""))
        for act in workflow_observations.get("actions", []):
            if isinstance(act, dict):
                parse_rendered_str(act.get("before_rendered", ""))
                parse_rendered_str(act.get("after_rendered", ""))
                parse_ax_snapshot(act.get("before_snapshot", ""))
                parse_ax_snapshot(act.get("after_snapshot", ""))
                tgt = act.get("target")
                if isinstance(tgt, dict):
                    add(tgt.get("role"), tgt.get("name"))
        for ds in workflow_observations.get("decision_states", []):
            if isinstance(ds, dict):
                parse_rendered_str(ds.get("rendered", ""))
                parse_ax_snapshot(ds.get("snapshot", ""))

    if scenario:
        dest_snaps = scenario.get("multi_state_snapshots", {})
        if isinstance(dest_snaps, dict):
            for snap in dest_snaps.values():
                parse_ax_snapshot(snap)

    return rows



def compact_ax_snapshot(tree: str, interactive: bool = True) -> str:
    """Linear-time AX tree compactor ported from vercel-labs/agent-browser (snapshot.rs::compact_tree).

    Retains interactive/named content lines and their direct ancestor chain,
    pruning empty structural wrapper nodes on link-dense portals.
    """
    if not isinstance(tree, str) or not tree.strip():
        return ""
    lines = tree.splitlines()
    keep = [False] * len(lines)
    ancestors: list[tuple[int, int]] = []
    for i, line in enumerate(lines):
        stripped = line.lstrip(" ")
        indent = (len(line) - len(stripped)) // 2
        while ancestors and ancestors[-1][1] >= indent:
            ancestors.pop()
        if "[ref=" in line or ": " in line or (not interactive and ' "' in line):
            keep[i] = True
            for anc_idx, _ in ancestors:
                keep[anc_idx] = True
        ancestors.append((i, indent))
    kept = [line for i, line in enumerate(lines) if keep[i]]
    return "\n".join(kept)


def annotate_observed_target_occurrences(targets: list[dict]) -> list[dict]:
    """Attach live duplicate counts and per-context indices (agent-browser RoleNameTracker pattern)."""
    annotated = [dict(target) for target in targets]
    global_groups: dict[tuple[str, str], list[int]] = {}
    context_groups: dict[tuple[str, str, str], list[int]] = {}
    for position, target in enumerate(annotated):
        role, name = target.get("role"), target.get("name")
        if isinstance(role, str) and isinstance(name, str):
            global_groups.setdefault((role, name), []).append(position)
            ctx = str(target.get("context") or "").strip()
            context_groups.setdefault((ctx, role, name), []).append(position)
    for positions in global_groups.values():
        for index, position in enumerate(positions):
            annotated[position]["observed_count"] = len(positions)
            annotated[position]["observed_index"] = index
    for positions in context_groups.values():
        for index, position in enumerate(positions):
            annotated[position]["context_count"] = len(positions)
            annotated[position]["context_index"] = index
    return annotated


def inspect_named_role_locator_grounding(source: str, observed_rows: list[dict]) -> dict:
    """Reject literal/regex role-name queries unsupported by all observed names.

    This is a narrow evidence check for named accessibility queries. It does not
    claim that a matching name is behaviorally correct; it prevents a generated
    POM from using a role/name pair that was never present in its exploration.
    """
    call = re.compile(
        r"getByRole\(\s*(['\"])(?P<role>[a-zA-Z_\-]+)\1\s*,\s*\{[^{}]*?\bname\s*:\s*(?P<name>"
        r"(['\"])(?P<literal>.*?)\4|/(?P<pattern>(?:\\.|[^/])*)/(?P<flags>[a-z]*))",
        re.DOTALL,
    )
    observations = [
        (row.get("role"), row.get("name")) for row in (observed_rows or [])
        if isinstance(row, dict) and isinstance(row.get("role"), str)
        and isinstance(row.get("name"), str)
    ]
    errors = []
    if re.search(r"\.locator\(\s*(['\"])\.\.\1\s*\)", source or ""):
        errors.append(
            "POM uses locator('..') to guess an ancestor scope; parent/ancestor relationships are not "
            "established by role/name observations. Use a direct, observed semantic locator or report a gap"
        )
    for match in call.finditer(source or ""):
        role = match.group("role")
        literal = match.group("literal")
        pattern = match.group("pattern")
        flags = match.group("flags") or ""
        candidates = [name for observed_role, name in observations if observed_role == role]
        if literal is not None:
            exact = bool(re.search(r"\bexact\s*:\s*true", match.group(0)))
            found = any(name == literal if exact else literal.casefold() in name.casefold()
                        for name in candidates)
            label = repr(literal)
        elif pattern is not None:
            try:
                regex_flags = re.IGNORECASE if "i" in flags else 0
                compiled = re.compile(pattern, regex_flags)
            except re.error:
                # JavaScript-only syntax is not interpreted as evidence. Leave
                # it for the browser/runtime validator instead of guessing.
                continue
            found = any(compiled.search(name) for name in candidates)
            label = f"/{pattern}/{flags}"
        else:
            continue
        if not found:
            alternatives = []
            for observed_role, name in observations:
                candidate = f"{observed_role}: {name}"
                if candidate not in alternatives:
                    alternatives.append(candidate)
                if len(alternatives) >= 12:
                    break
            alternative_text = "; observed role/name evidence includes: " + "; ".join(alternatives) if alternatives else ""
            generic_note = (
                "; the generic role is not a reliable named query target; use observed text or an observed named role"
                if role == "generic" else ""
            )
            errors.append(
                f"Named role query getByRole({role!r}, name={label}) matched no observed "
                f"accessible name for role {role!r}{generic_note}{alternative_text}"
            )
    return {"passed": not errors, "errors": errors}


def disambiguate_observed_targets(source: str, trace: dict) -> str:
    """Replace ambiguous first/nth choice with the occurrence observed at action time."""
    if not source or "this.root" in source or "// [PROVENANCE:" in source:
        return source
    targets = {}
    ambiguous = set()
    for action in trace.get("actions", []):
        if action.get("action") != "click":
            continue
        target = action.get("target", {})
        verified_loc = target.get("playwright_locator")
        if isinstance(verified_loc, str) and verified_loc and verified_loc in source:
            # Trust Playwright's live browser_generate_locator output instead of re-indexing via regex.
            continue
        role, name = target.get("role"), target.get("name")
        count, index = target.get("observed_count", 1), target.get("observed_index", 0)
        # MCP/browser evidence is sometimes serialized as decimal strings. Accept
        # only canonical non-negative integers so trace-grounded occurrence data
        # survives JSON/string normalization without accepting arbitrary values.
        if isinstance(count, str) and re.fullmatch(r"\d+", count):
            count = int(count)
        if isinstance(index, str) and re.fullmatch(r"\d+", index):
            index = int(index)
        if not isinstance(role, str) or not isinstance(name, str) or type(count) is not int or type(index) is not int:
            continue
        if count <= 1 or index < 0 or index >= count:
            continue
        key = (role, name)
        if key in targets and targets[key] != index:
            ambiguous.add(key)
        else:
            targets[key] = index

    result = source

    # Normalize dynamic numeric counter badges (e.g. 'Issues (29)' or /Issues\s*\(29\)/i)
    # into anchored regexes so tests do not break when counts change on replay.
    def _normalize_counter_badge(m: re.Match) -> str:
        r_role = m.group("role")
        raw_label = (m.group("str_name") or m.group("re_name") or "").strip()
        raw_label = raw_label.replace("\\(", "(").replace("\\)", ")").replace("\\s*", " ").replace("\\s+", " ")
        bm = re.match(r"^(.+?)\s*\(\d[\d,.kKmM]*\)$", raw_label)
        if not bm:
            return m.group(0)
        base_esc = re.escape(bm.group(1).strip()).replace("/", "\\/")
        return f"getByRole({r_role!r}, {{ name: /^{base_esc}(?:\\s*\\(\\d[\\d,.kKmM]*\\))?$/i }})"

    badge_call = re.compile(
        r"\bgetByRole\(\s*(['\"])(?P<role>link|tab|menuitem|button)\1\s*,\s*\{[^{}]*?\bname\s*:\s*"
        r"(?:(['\"])(?P<str_name>(?:\\.|[^'\"\\])+)\3|/(?P<re_name>(?:\\.|[^/])+)/[a-z]*)[^{}]*\}\s*\)"
    )
    result = badge_call.sub(_normalize_counter_badge, result)

    # Disambiguate string-literal getByRole(role, { name: '...' }) collisions FIRST
    # Resolution order:
    # 1. Check getByRole(role, { name, exact: true }) against snapshot -> if count === 1, emit it.
    # 2. If count > 1, scope inside nearest named landmark/container with exact: true.
    # 3. Only if still ambiguous inside the same container, use trace-recorded .nth(observed_index). (No .first() fallback.)
    _LANDMARK_ROLES = (
        "navigation", "region", "dialog", "main", "banner", "contentinfo",
        "complementary", "form", "table", "tablist", "article",
    )
    action_records_map = {}
    for action in trace.get("actions", []):
        t = action.get("target", {})
        if not isinstance(t, dict):
            continue
        tr, tn = t.get("role"), t.get("name")
        if isinstance(tr, str) and isinstance(tn, str) and tn:
            obs_idx = t.get("observed_index")
            if isinstance(obs_idx, str) and re.fullmatch(r"\d+", obs_idx):
                obs_idx = int(obs_idx)
            action_records_map[(tr, tn)] = {
                "records": t.get("snapshot_role_records"),
                "landmark": t.get("landmark"),
                "observed_index": obs_idx if type(obs_idx) is int and obs_idx >= 0 else None,
            }

    default_records = trace.get("final_role_records") or [
        [r, n, "", ""] for r, n in (trace.get("final_role_names") or [])
    ]

    if action_records_map or default_records:
        str_role_call = re.compile(
            r"\bgetByRole\(\s*(['\"])(?P<role>[a-zA-Z_\-]+)\1\s*,\s*\{(?P<opts>[^{}]*?\bname\s*:\s*(?P<nq>['\"])(?P<name>(?:\\.|[^'\"\\])+)(?P=nq)[^{}]*)\}\s*\)"
            r"(?!\s*\.\s*(?:first|last|nth|filter|all|count|getByRole)\b)"
        )

        def _resolve_string_role(m: re.Match) -> str:
            r_role = m.group("role")
            r_name = m.group("name").replace("\\'", "'").replace('\\"', '"')
            opts = m.group("opts")
            has_exact_true = bool(re.search(r"\bexact\s*:\s*true\b", opts))
            info = action_records_map.get((r_role, r_name))
            records = (info.get("records") if info and info.get("records") else None) or default_records
            if not records:
                return m.group(0)

            substr_count = sum(
                1 for rec in records
                if rec[0] == r_role and r_name.lower() in rec[1].lower()
            )
            exact_count = sum(
                1 for rec in records
                if rec[0] == r_role and rec[1] == r_name
            )
            if not has_exact_true and substr_count <= 1:
                return m.group(0)
            if has_exact_true and exact_count <= 1:
                return m.group(0)

            inner_expr = f"getByRole({r_role!r}, {{ name: {r_name!r}, exact: true }})"
            if exact_count == 1:
                return inner_expr

            if exact_count > 1:
                lm = info.get("landmark") if info else None
                lm_role = lm.get("role", "") if isinstance(lm, dict) else ""
                lm_name = lm.get("name", "") if isinstance(lm, dict) else ""
                if not lm_role:
                    for rec in records:
                        if rec[0] == r_role and rec[1] == r_name and len(rec) >= 4 and rec[2]:
                            lm_role, lm_name = rec[2], rec[3]
                            break

                obs_idx = info.get("observed_index") if info else None
                if lm_role in _LANDMARK_ROLES and (lm_name or lm_role == "main"):
                    lm_expr = (
                        f"getByRole({lm_role!r}, {{ name: {lm_name!r}, exact: true }})"
                        if lm_name else f"getByRole({lm_role!r})"
                    )
                    container_exact_count = sum(
                        1 for rec in records
                        if rec[0] == r_role and rec[1] == r_name and len(rec) >= 4
                        and rec[2] == lm_role and rec[3] == lm_name
                    )
                    scoped_expr = f"{lm_expr}.{inner_expr}"
                    if container_exact_count > 1 and obs_idx is not None:
                        return f"{scoped_expr}.nth({obs_idx})"
                    return scoped_expr

                if obs_idx is not None:
                    return f"{inner_expr}.nth({obs_idx})"
                return inner_expr

            return m.group(0)

        def _resolve_if_unscoped(m: re.Match) -> str:
            prefix = result[:m.start()]
            if re.search(r"(?:getByRole|filter|locator|frameLocator)\([^)]*\)\s*\.\s*$", prefix):
                return m.group(0)
            return _resolve_string_role(m)

        result = str_role_call.sub(_resolve_if_unscoped, result)

    for (role, name), index in targets.items():
        if (role, name) in ambiguous:
            continue
        role_literals = rf"(?:{re.escape(repr(role))}|{re.escape(chr(34) + role + chr(34))})"
        name_literals = rf"(?:{re.escape(repr(name))}|{re.escape(chr(34) + name + chr(34))})"
        call = re.compile(
            rf"getByRole\(\s*{role_literals}\s*,\s*\{{[^{{}}]*?\bname\s*:\s*{name_literals}[^{{}}]*\}}\s*\)"
            rf"(?:\.first\(\)|\.nth\(\d+\))?"
        )

        def bind(match):
            if result[match.end():].lstrip().startswith(".filter("):
                return match.group(0)
            before = result[:match.start()]
            if re.search(r"(?:getByRole|filter|locator|frameLocator)\([^)]*\)\s*\.\s*$", before):
                return match.group(0)
            assignment = re.search(
                r"(?:readonly\s+)?(?:this\.)?(\w+)\s*=\s*(?:(?:this\.)?page\.)?$", before)
            if assignment:
                property_name = re.escape(assignment.group(1))
                if re.search(
                        rf"(?:this\.)?{property_name}\s*\.\s*(?:nth\(\s*(?:\d+|index|i)\s*\)|first\(\)|last\(\)|all\(\))",
                        result):
                    return match.group(0)
            base = re.sub(r"\.(?:first|nth)\(\d*\)$", "", match.group(0))
            return f"{base}.nth({index})"

        result = call.sub(bind, result)

    for key_str in trace.get("duplicate_roles", {}):
        if ":" not in key_str:
            continue
        d_role, d_name = key_str.split(":", 1)
        if not d_role or not d_name:
            continue
        role_literals = rf"(?:{re.escape(repr(d_role))}|{re.escape(chr(34) + d_role + chr(34))})"
        name_literals = rf"(?:{re.escape(repr(d_name))}|{re.escape(chr(34) + d_name + chr(34))})"
        dup_call = re.compile(
            rf"getByRole\(\s*{role_literals}\s*,\s*\{{[^{{}}]*?\bname\s*:\s*{name_literals}[^{{}}]*\}}\s*\)"
            rf"(?!\s*\.\s*(?:first|last|nth|filter|all|count)\b)"
        )
        result = dup_call.sub(lambda m: m.group(0) if re.search(r"(?:getByRole|filter|locator|frameLocator)\([^)]*\)\s*\.\s*$", result[:m.start()]) else f"{m.group(0)}.first()", result)

    final_role_names = trace.get("final_role_names", [])
    if final_role_names or default_records or action_records_map:
        regex_role_call = re.compile(
            r"\bgetByRole\(\s*(['\"])(?P<role>[a-zA-Z_\-]+)\1\s*,\s*\{[^{}]*?\bname\s*:\s*/(?P<pattern>(?:\\.|[^/])+)/(?P<flags>[a-z]*)[^{}]*\}\s*\)"
            r"(?!\s*\.\s*(?:first|last|nth|filter|all|count|getByRole)\b)"
        )

        def _bind_regex_landmark_or_nth(m: re.Match) -> str:
            r_role = m.group("role")
            pat = m.group("pattern")
            flags = re.IGNORECASE if "i" in (m.group("flags") or "") else 0
            try:
                compiled = re.compile(pat, flags)
            except re.error:
                return m.group(0)

            # Find matching action target (e.g. 'Issues (29)' matching /^Issues(?:\s*\(\d[\d,.kKmM]*\))?$/i)
            matched_info = None
            for (act_r, act_n), ainfo in action_records_map.items():
                if act_r == r_role and compiled.search(act_n):
                    matched_info = ainfo
                    break

            records = (matched_info.get("records") if matched_info and matched_info.get("records") else None) or default_records
            if not records:
                return m.group(0)

            matches = sum(1 for rec in records if rec[0] == r_role and compiled.search(rec[1]))
            if default_records and records is not default_records:
                matches = max(matches, sum(1 for rec in default_records if rec[0] == r_role and compiled.search(rec[1])))
            if matches <= 1:
                return m.group(0)

            lm = matched_info.get("landmark") if matched_info else None
            lm_role = lm.get("role", "") if isinstance(lm, dict) else ""
            lm_name = lm.get("name", "") if isinstance(lm, dict) else ""
            if not lm_role:
                for rec in records:
                    if rec[0] == r_role and compiled.search(rec[1]) and len(rec) >= 4 and rec[2]:
                        lm_role, lm_name = rec[2], rec[3]
                        break

            obs_idx = matched_info.get("observed_index") if matched_info else None
            if lm_role in _LANDMARK_ROLES and (lm_name or lm_role == "main"):
                lm_expr = (
                    f"getByRole({lm_role!r}, {{ name: {lm_name!r}, exact: true }})"
                    if lm_name else f"getByRole({lm_role!r})"
                )
                container_matches = sum(
                    1 for rec in records
                    if rec[0] == r_role and compiled.search(rec[1]) and len(rec) >= 4
                    and rec[2] == lm_role and rec[3] == lm_name
                )
                scoped_expr = f"{lm_expr}.{m.group(0)}"
                if container_matches > 1 and obs_idx is not None:
                    return f"{scoped_expr}.nth({obs_idx})"
                return scoped_expr

            if obs_idx is not None:
                return f"{m.group(0)}.nth({obs_idx})"
            return m.group(0)

        result = regex_role_call.sub(
            lambda m: m.group(0) if re.search(r"(?:getByRole|filter|locator|frameLocator)\([^)]*\)\s*\.\s*$", result[:m.start()]) else _bind_regex_landmark_or_nth(m),
            result,
        )

    return result


def bind_naked_role_targets(source: str, trace_or_handoff: dict) -> str:
    """Replace naked getByRole('link') or getByRole('button') with trace-grounded observed targets."""
    if not source or not isinstance(trace_or_handoff, dict) or "this.root" in source or "// [PROVENANCE:" in source:
        return source

    actions = trace_or_handoff.get("actions", [])
    if not actions and "workflow_observations" in trace_or_handoff:
        actions = trace_or_handoff["workflow_observations"].get("actions", [])
    if not actions and "dom_observation" in trace_or_handoff:
        dom_obs = trace_or_handoff.get("dom_observation", {})
        if isinstance(dom_obs, dict):
            actions = dom_obs.get("workflow_observations", {}).get("actions", [])

    clicked_targets = {}
    for action in actions:
        if not isinstance(action, dict):
            continue
        act_info = action.get("action")
        act_name = act_info.get("action") if isinstance(act_info, dict) else act_info
        if act_name in ("click", "press"):
            target = action.get("target", {})
            if isinstance(target, dict):
                role = target.get("role")
                name = target.get("name")
                if role in ("link", "button") and isinstance(name, str) and name.strip():
                    clean = name.strip().splitlines()[0].strip()
                    if clean and role not in clicked_targets:
                        clicked_targets[role] = clean

    if not clicked_targets:
        return source

    def repl(match):
        role = match.group(1)
        if role in clicked_targets:
            target_name = clicked_targets[role]
            escaped = re.escape(target_name)
            return f"getByRole('{role}', {{ name: /{escaped}/i }})"
        return match.group(0)

    pattern = re.compile(r"getByRole\(\s*['\"](link|button)['\"]\s*\)")
    return pattern.sub(repl, source)

