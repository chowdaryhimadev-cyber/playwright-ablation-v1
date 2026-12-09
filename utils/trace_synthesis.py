"""Ground test synthesis in the executed journey, not entire page snapshots."""
import json
import re
from collections import Counter

from schemas import WorkflowActionObservation


def _strip_pua_icons(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\ue000-\uf8ff]", " ", text or "")).strip()


def _ax_node_candidate_names(node) -> set[str]:
    names: set[str] = set()
    for raw in (getattr(node, "effective_name", None), getattr(node, "name", None), getattr(node, "inline_text", None)):
        if raw:
            names.add(raw)
            cleaned = _strip_pua_icons(raw)
            if cleaned:
                names.add(cleaned)
    child_texts: list[str] = []
    for ch in getattr(node, "children", ()) or ():
        ch_role = (getattr(ch, "role", "") or "").lower()
        if ch_role in ("text", "generic", "strong", "emphasis", "paragraph", "span"):
            ch_val = getattr(ch, "inline_text", None) or getattr(ch, "name", None) or ""
            cleaned_ch = _strip_pua_icons(ch_val)
            if cleaned_ch:
                child_texts.append(cleaned_ch)
    if child_texts:
        names.add(" ".join(child_texts))
    return names


def compact_workflow_trace(observations: dict, max_characters: int | None = None) -> dict:
    from agents.flow_explorer import AXTreeParser
    parser = AXTreeParser()

    def nodes(snapshot):
        result = []
        def visit(node):
            result.append(node)
            for child in node.children:
                visit(child)
        for root in parser.parse(snapshot):
            visit(root)
        return result

    def semantic(node):
        name = node.name or node.inline_text or node.value
        if not name:
            return None
        row = {"role": node.role, "name": name}
        for key in ("url", "value", "checked", "selected", "expanded", "invalid"):
            value = getattr(node, key)
            if value is not None:
                row[key] = value
        if node.parent and node.parent.name:
            row["parent"] = {"role": node.parent.role, "name": node.parent.name}
        from utils.trace_compiler import find_parent_role, get_unique_anchor_in_container
        parent_container = find_parent_role(node)
        if parent_container:
            anchor = get_unique_anchor_in_container(parent_container, node.effective_name)
            if anchor:
                row["container"] = {"role": parent_container.role, "anchor": anchor}
        return row

    def rows(snapshot):
        return [row for node in nodes(snapshot) if (row := semantic(node))]

    def rendered(raw):
        if not raw:
            return {"text": "", "controls": []}
        if "### Result" not in raw:
            return {"text": raw, "controls": []}
        result = json.JSONDecoder().raw_decode(raw.split("### Result", 1)[-1].lstrip())[0]
        if not isinstance(result, dict) or not isinstance(result.get("text"), str):
            raise ValueError("Rendered trace lacks actual observed text")
        return result

    def difference(before, after):
        old = Counter(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in before)
        new = Counter(json.dumps(row, ensure_ascii=False, sort_keys=True) for row in after)
        removed = [json.loads(row) for row in (old - new).elements()]
        added = [json.loads(row) for row in (new - old).elements()]
        return {"removed": removed[:15], "added": added[:15]}

    from utils.trace_compiler import find_parent_role, get_unique_anchor_in_container
    result = {"status": observations.get("status", "observed"), "actions": [],
              "evidence_scope": "OBSERVED_TRACE_NOT_CORRECTNESS_PROOF"}
    if observations.get("gap"):
        result["gap"] = observations.get("gap", "")
    if result["status"] not in ("observed", "read_only_observed", "gap"):
        result["status"] = "observed"
    for raw in observations.get("actions", []):
        record = WorkflowActionObservation.model_validate(raw)
        before = nodes(record.before_snapshot)
        if record.action.action == 'reload':
            if record.target.get('role') != 'document' or record.target.get('name') != record.before_url:
                raise ValueError('Reload must bind to the observed document URL')
            before_rows = rows(record.before_snapshot)
            persistence = [row for row in before_rows if row['role'] in ('row', 'cell', 'heading', 'spinbutton')]
            result['actions'].append({'sequence': record.sequence, 'action': 'reload',
                'target': {'role': 'document', 'name': record.before_url},
                'before_url': record.before_url, 'after_url': record.after_url,
                'persistence_baseline': persistence[:20]})
            continue
        if record.action.action == 'handle_dialog':
            dlg_entry: dict = {
                'sequence': record.sequence,
                'action': 'handle_dialog',
                'target': {'role': 'document', 'name': record.before_url},
                'dialog_action': record.action.dialog_action or 'accept',
                'before_url': record.before_url,
                'after_url': record.after_url,
            }
            if record.action.prompt_text:
                dlg_entry['prompt_text'] = record.action.prompt_text
            if record.dialog_events:
                dlg_entry['dialog_events'] = [d.model_dump() for d in record.dialog_events]
            result['actions'].append(dlg_entry)
            continue
        ref_val = str(record.target.get("ref") or "")
        matched = None
        if ref_val.startswith(("iframe:", "shadow:", "cursor:")):
            target = {"role": record.target.get("role"), "name": record.target.get("name"), "ref": ref_val}
            for k in (
                "frame_path",
                "frame_index",
                "iframe_id",
                "playwright_locator",
                "captured_locator",
                "captured_locator_count",
                "captured_locator_verified",
            ):
                if record.target.get(k) is not None:
                    target[k] = record.target.get(k)
            target["observed_count"] = 1
            target["observed_index"] = 0
        else:
            matched = [node for node in before if node.ref == record.target.get("ref")]
            target_name = record.target.get("name") or ""
            if (
                len(matched) != 1
                or matched[0].role != record.target.get("role")
                or (
                    matched[0].effective_name != target_name
                    and target_name not in _ax_node_candidate_names(matched[0])
                    and not (not matched[0].effective_name and target_name == matched[0].role)
                )
            ):
                raise ValueError("Action target is not bound to its observed AX state")
            resolved_name = (
                target_name
                if target_name and target_name in _ax_node_candidate_names(matched[0])
                else matched[0].effective_name
            )
            target = {"role": matched[0].role, "name": resolved_name}
        if record.target.get("playwright_locator"):
            target["playwright_locator"] = record.target["playwright_locator"]
        if record.target.get("captured_locator"):
            target["captured_locator"] = str(record.target["captured_locator"])
        if "captured_locator_verified" in record.target and record.target["captured_locator_verified"] is not None:
            _v = record.target["captured_locator_verified"]
            target["captured_locator_verified"] = _v is True or str(_v).strip().lower() == "true"
        if "captured_locator_count" in record.target and record.target["captured_locator_count"] is not None:
            _c = record.target["captured_locator_count"]
            if isinstance(_c, int) and not isinstance(_c, bool):
                target["captured_locator_count"] = _c
            elif isinstance(_c, str) and _c.strip().isdigit():
                target["captured_locator_count"] = int(_c.strip())
        if record.target.get("container_anchor_text"):
            target["container_anchor_text"] = record.target["container_anchor_text"]
        if record.target.get('interactive_text') == 'True':
            target['interactive_text'] = True
            target['dom_text'] = record.target.get('dom_text', target['name'])
        if matched:
            if matched[0].role == 'link' and matched[0].url:
                target['url'] = matched[0].url
            if matched[0].role == 'spinbutton':
                target['name'] = matched[0].name

            def _node_frame_scope(n):
                chain = []
                cur = getattr(n, "parent", None)
                while cur is not None:
                    if (getattr(cur, "role", "") or "").strip().lower() == "iframe":
                        chain.append((
                            (getattr(cur, "effective_name", None) or getattr(cur, "name", "") or "").strip(),
                            (getattr(cur, "ref", "") or "").strip(),
                        ))
                    cur = getattr(cur, "parent", None)
                m_f = re.match(r"^(f\d+)e\d+$", str(getattr(n, "ref", "") or ""))
                return (tuple(chain), m_f.group(1) if m_f else "")

            if target.get("captured_locator_verified") is True and target.get("captured_locator_count") == 1:
                target["observed_count"] = 1
                target["observed_index"] = 0
            else:
                target_frame_scope = _node_frame_scope(matched[0])
                if target["name"]:
                    peers = [
                        node for node in before
                        if node.role == matched[0].role
                        and node.effective_name == matched[0].effective_name
                        and _node_frame_scope(node) == target_frame_scope
                    ]
                else:
                    peers = [
                        node for node in before
                        if node.role == matched[0].role
                        and _node_frame_scope(node) == target_frame_scope
                    ]
                target["observed_count"] = len(peers)
                target["observed_index"] = peers.index(matched[0])
            if matched[0].parent and matched[0].parent.name:
                target["parent"] = {"role": matched[0].parent.role, "name": matched[0].parent.name}
            parent_container = find_parent_role(matched[0])
            if parent_container:
                anchor = get_unique_anchor_in_container(parent_container, matched[0].effective_name)
                if anchor:
                    target["container"] = {"role": parent_container.role, "anchor": anchor}
            landmark_node = find_parent_role(matched[0], target_roles=('navigation', 'region', 'dialog', 'main'))
            if landmark_node:
                lm_name = (getattr(landmark_node, "effective_name", None) or getattr(landmark_node, "name", None) or "").strip()
                if lm_name or landmark_node.role == "main":
                    target["landmark"] = {"role": landmark_node.role, "name": lm_name}
        # Capture compact (role, name, landmark_role, landmark_name) for this target's role/substring matches
        action_role_records = []
        t_role = target.get("role")
        t_name_low = (target.get("name") or "").lower()
        if isinstance(t_role, str) and t_name_low:
            for bnode in before:
                br = getattr(bnode, "role", None)
                bn = getattr(bnode, "effective_name", None) or getattr(bnode, "name", None) or ""
                if br == t_role and isinstance(bn, str) and t_name_low in bn.lower():
                    blm = find_parent_role(bnode, target_roles=('navigation', 'region', 'dialog', 'main'))
                    blm_r = blm.role if blm else ""
                    blm_n = ((getattr(blm, "effective_name", None) or getattr(blm, "name", None) or "").strip()) if blm else ""
                    if blm_r and not blm_n and blm_r != "main":
                        blm_r, blm_n = "", ""
                    action_role_records.append([br, bn, blm_r, blm_n])
        if action_role_records:
            target["snapshot_role_records"] = action_role_records[:30]
        step = {"sequence": record.sequence, "action": record.action.action, "target": target,
                "before_url": record.before_url, "after_url": record.after_url}
        # Deduplicate consecutive identical clicks on toggle or repeating controls
        if step["action"] == "click" and result["actions"]:
            prev = result["actions"][-1]
            if (prev.get("action") == "click" and
                prev.get("target", {}).get("name") == target.get("name") and
                prev.get("target", {}).get("role") == target.get("role")):
                continue
        if record.action.action == "type":
            step.update(value=record.action.text, value_source=record.action.text_source, submit=record.action.submit)
            if record.action.credential_env:
                step['credential_env'] = record.action.credential_env
        elif record.action.action == "select":
            step["option_value"] = record.action.option_value
        after_rows = rows(record.after_snapshot)
        if record.before_url != record.after_url:
            def is_transient_or_ad(node):
                curr = node
                while curr:
                    role = getattr(curr, "role", "") or ""
                    name = (getattr(curr, "name", "") or "").lower()
                    if role in ("insertion", "complementary", "dialog") or "banner" in role or "ad" in name or "google" in name:
                        return True
                    curr = getattr(curr, "parent", None)
                return False

            headings = [semantic(node) for node in nodes(record.after_snapshot)
                        if node.role == "heading" and (node.level in (1, 2) or not node.level)
                        and (node.effective_name or "").strip()
                        and not is_transient_or_ad(node)
                        and len((node.effective_name or "").strip()) < 80]
            step["observed_primary_headings"] = headings[:1]
        old, new = rendered(record.before_rendered), rendered(record.after_rendered)
        hidden_lists = {str(h).strip() for h in (new.get("hiddenLists") or []) if h}
        if record.action.action != "type" or getattr(record.action, "submit", False) or old.get("text") != new.get("text"):
            sem_delta = difference(rows(record.before_snapshot), after_rows)
            if hidden_lists and isinstance(sem_delta, dict):
                sem_delta = {
                    k: [r for r in v if not (isinstance(r, dict) and r.get("role") == "list" and (r.get("name") or "").strip() in hidden_lists)]
                    for k, v in sem_delta.items()
                }
            step["semantic_delta"] = sem_delta
            step["rendered_control_delta"] = difference(old.get("controls", []), new.get("controls", []))
            step["rendered_text_delta"] = difference(old["text"].splitlines(), new["text"].splitlines())
        if record.dialog_events:
            step["dialog_events"] = [d.model_dump() for d in record.dialog_events]
        if record.before_input_values:
            step["before_input_values"] = dict(record.before_input_values)
        if record.after_input_values:
            step["after_input_values"] = dict(record.after_input_values)
        if getattr(record, "observed_wait_ms", 0):
            step["observed_wait_ms"] = int(record.observed_wait_ms)
        result["actions"].append(step)
    # Preserve changes that appeared after the immediate action observation.
    final_rendered_text = ""
    if observations.get("decision_states") and result["actions"]:
        last = observations["decision_states"][-1]
        action = observations["actions"][-1]
        final_rendered_text = rendered(last.get("rendered", "")).get("text", "")
        if last["url"] == action["after_url"]:
            old, new = rendered(action["after_rendered"]), rendered(last["rendered"])
            settled_hidden = {str(h).strip() for h in (new.get("hiddenLists") or []) if h}
            settled_sem = difference(rows(action["after_snapshot"]), rows(last["snapshot"]))
            if settled_hidden and isinstance(settled_sem, dict):
                settled_sem = {
                    k: [r for r in v if not (isinstance(r, dict) and r.get("role") == "list" and (r.get("name") or "").strip() in settled_hidden)]
                    for k, v in settled_sem.items()
                }
            result["settled_semantic_delta"] = settled_sem
            result["settled_rendered_control_delta"] = difference(old.get("controls", []), new.get("controls", []))
            result["settled_rendered_text_delta"] = difference(old["text"].splitlines(), new["text"].splitlines())
    elif observations.get("actions"):
        final_rendered_text = rendered(observations["actions"][-1].get("after_rendered", "")).get("text", "")
    if final_rendered_text:
        result["final_observed_text_lines"] = [
            line.strip() for line in final_rendered_text.splitlines() if line.strip()
        ][:60]
    # Track duplicate non-interactive/content roles (e.g. repeated headings) via agent-browser RoleNameTracker
    final_snap = ""
    final_rendered_raw = ""
    if observations.get("decision_states") and result["actions"]:
        final_snap = observations["decision_states"][-1].get("snapshot", "")
        final_rendered_raw = observations["decision_states"][-1].get("rendered", "")
    elif observations.get("actions"):
        final_snap = observations["actions"][-1].get("after_snapshot", "")
        final_rendered_raw = observations["actions"][-1].get("after_rendered", "")
    elif observations.get("initial_snapshot"):
        final_snap = observations.get("initial_snapshot", "")
        final_rendered_raw = observations["initial_rendered", ""] if False else observations.get("initial_rendered", "")
    if final_snap:
        from utils.ax_snapshot_engine import RoleNameTracker
        from utils.trace_compiler import find_parent_role
        final_rendered_dict = rendered(final_rendered_raw) if final_rendered_raw else {}
        final_nodes = parser.attach_rendered_geometry(nodes(final_snap), final_rendered_dict)
        non_visible_targets = []
        seen_nv = set()
        for h in (final_rendered_dict.get("hiddenLists") or []):
            hs = str(h).strip()
            if hs and ("list", hs) not in seen_nv:
                seen_nv.add(("list", hs))
                non_visible_targets.append({"role": "list", "name": hs})
        if final_rendered_dict.get("hiddenLists"):
            result["hidden_lists"] = final_rendered_dict["hiddenLists"][:30]
        tracker = RoleNameTracker()
        final_role_names = []
        final_role_records = []
        _lm_roles = ('navigation', 'region', 'dialog', 'main', 'banner', 'contentinfo', 'complementary', 'form', 'table', 'tablist', 'article')
        for idx, fnode in enumerate(final_nodes):
            r = getattr(fnode, "role", None)
            n = getattr(fnode, "effective_name", None) or getattr(fnode, "name", None) or ""
            if not getattr(fnode, "is_visible", True) or getattr(fnode, "box_w", None) == 0 or getattr(fnode, "box_h", None) == 0:
                if r in ("list", "table", "grid", "tree") and n and (r, n) not in seen_nv:
                    seen_nv.add((r, n))
                    non_visible_targets.append({"role": r, "name": n})
                continue
            if isinstance(r, str) and isinstance(n, str) and n:
                tracker.track(r, n, idx)
                if len(final_role_names) < 250:
                    final_role_names.append([r, n])
                    flm = find_parent_role(fnode, target_roles=_lm_roles)
                    flm_r = flm.role if flm else ""
                    flm_n = ((getattr(flm, "effective_name", None) or getattr(flm, "name", None) or "").strip()) if flm else ""
                    if flm_r and not flm_n and flm_r != "main":
                        flm_r, flm_n = "", ""
                    final_role_records.append([r, n, flm_r, flm_n])
        dups = tracker.get_duplicates()
        if dups:
            result["duplicate_roles"] = dups
        if final_role_names:
            result["final_role_names"] = final_role_names
            result["final_role_records"] = final_role_records[:120]
        if non_visible_targets:
            result["non_visible_targets"] = non_visible_targets[:30]
    if not result["actions"]:
        result["observed_baseline"] = rows(observations.get("initial_snapshot", ""))
        result["rendered_baseline"] = rendered(observations.get("initial_rendered", ""))
    if max_characters is None:
        # Long journeys need more action evidence, not repeated raw snapshots.
        # This projection feeds the deterministic compiler; numeric LLM requests
        # still receive only their separately bounded field/candidate tables.
        max_characters = min(120000, 40000 + max(0, len(result['actions'])) * 12000)
    if len(json.dumps(result, ensure_ascii=False)) > max_characters:
        # Prune verbose baseline/record payloads before failing the synthesis budget.
        if "rendered_baseline" in result and isinstance(result["rendered_baseline"], list):
            result["rendered_baseline"] = result["rendered_baseline"][:40]
        if "observed_baseline" in result and isinstance(result["observed_baseline"], list):
            result["observed_baseline"] = result["observed_baseline"][:60]
        if "final_role_records" in result and isinstance(result["final_role_records"], list):
            result["final_role_records"] = result["final_role_records"][:60]
    if len(json.dumps(result, ensure_ascii=False)) > max_characters:
        if "rendered_baseline" in result:
            result["rendered_baseline"] = []
        if "observed_baseline" in result and isinstance(result["observed_baseline"], list):
            result["observed_baseline"] = result["observed_baseline"][:20]
        if "final_role_records" in result:
            result["final_role_records"] = []
    if len(json.dumps(result, ensure_ascii=False)) > max_characters:
        raise ValueError("Scoped workflow evidence exceeds synthesis context budget; refine observation scope before generation")
    return result
