"""Ground test synthesis in the executed journey, not entire page snapshots."""
import json
import re
from collections import Counter

from agents.explorer_v2.stage1_hygiene import compact_ax_lines, strip_pua_icons
from schemas import WorkflowActionObservation
from schemas.test_plan_ir import TraceStep
from utils.locator_resolver import (
    extract_sibling_combobox_options,
    strip_occluded_background_navigation_scope,
)


def compact_control_states_delta(
    before_cs: list[dict] | None,
    after_cs: list[dict] | None,
    *,
    target: dict | None = None,
    action_kind: str = "",
) -> tuple[list[dict], list[dict]]:
    """Prune unchanged non-target control snapshots on EVERY step so multi-step flows stay under budget while preserving all real deltas."""
    b_list = [c for c in (before_cs or []) if isinstance(c, dict)]
    a_list = [c for c in (after_cs or []) if isinstance(c, dict)]
    if not b_list and not a_list:
        return [], []

    _state_keys = (
        "checked",
        "selected",
        "disabled",
        "expanded",
        "dom_value",
        "aria_checked",
        "aria_selected",
        "aria_expanded",
        "aria_pressed",
        "aria_invalid",
        "aria_valuetext",
    )
    tgt = target or {}
    tgt_name = str(tgt.get("name") or "").strip().lower()
    tgt_role = str(tgt.get("role") or "").strip().lower()
    act_low = (action_kind or "").strip().lower()

    def _is_relevant_target(c: dict) -> bool:
        c_role = str(c.get("role") or "").strip().lower()
        c_name = str(c.get("accessible_name") or c.get("name") or "").strip().lower()
        if c.get("portal_role") in ("dialog", "alertdialog") or c.get("container_role") in ("dialog", "alertdialog"):
            return True
        if tgt_name and c_name == tgt_name and (not tgt_role or c_role == tgt_role):
            return True
        if act_low == "select" and c_role in ("combobox", "listbox"):
            return True
        return False

    def _has_active_non_default_state(c: dict) -> bool:
        c_role = str(c.get("role") or "").strip().lower()
        c_type = str(c.get("input_type") or "").strip().lower()
        if c.get("checked") is True or c.get("selected") is True or c.get("expanded") is True:
            return True
        if c.get("aria_invalid") or c.get("portal_role") in ("dialog", "alertdialog"):
            return True
        # HTML checkboxes/radios default to dom_value="on" even when unchecked — do not treat as active!
        if c_role not in ("checkbox", "radio", "switch") and c_type not in ("checkbox", "radio"):
            dv = str(c.get("dom_value") or "").strip()
            if dv:
                return True
        return False

    b_by_key = {str(c.get("key") or f"__b{i}"): c for i, c in enumerate(b_list)}
    a_by_key = {str(c.get("key") or f"__a{i}"): c for i, c in enumerate(a_list)}
    kept_before: list[dict] = []
    kept_after: list[dict] = []

    if b_list and a_list:
        newly_mounted = 0
        for k, ac in a_by_key.items():
            bc = b_by_key.get(k)
            is_tgt = _is_relevant_target(ac)
            if bc is not None:
                changed = any(bc.get(sk) != ac.get(sk) for sk in _state_keys)
                if changed or is_tgt:
                    kept_before.append(bc)
                    kept_after.append(ac)
            else:
                if is_tgt:
                    kept_after.append(ac)
                elif _has_active_non_default_state(ac) and newly_mounted < 10:
                    newly_mounted += 1
                    kept_after.append(ac)
    elif b_list:
        active_cnt = 0
        for bc in b_list:
            if _is_relevant_target(bc):
                kept_before.append(bc)
            elif _has_active_non_default_state(bc) and active_cnt < 10:
                active_cnt += 1
                kept_before.append(bc)
    elif a_list:
        active_cnt = 0
        for ac in a_list:
            if _is_relevant_target(ac):
                kept_after.append(ac)
            elif _has_active_non_default_state(ac) and active_cnt < 10:
                active_cnt += 1
                kept_after.append(ac)

    return kept_before, kept_after


def _normalize_trace_step(step: dict) -> dict:
    """Validate and normalize a compact trace step against the shared TraceStep contract."""
    return TraceStep.model_validate(step).model_dump(exclude_unset=True, by_alias=True)


class CompactionOverflowError(ValueError):
    """Typed overflow error raised when strictly protected invariants exceed synthesis budget."""

    def __init__(
        self,
        message: str,
        *,
        step_index: int | None = None,
        current_chars: int = 0,
        max_characters: int = 0,
        protected_breakdown: dict[str, int] | None = None,
        recommended_scope: str = "main",
    ) -> None:
        prefixed = message if message.startswith("COMPACTION_OVERFLOW:") else f"COMPACTION_OVERFLOW: {message}"
        super().__init__(prefixed)
        self.step_index = step_index
        self.current_chars = int(current_chars)
        self.max_characters = int(max_characters)
        self.protected_breakdown = dict(protected_breakdown or {})
        self.recommended_scope = recommended_scope


def _strip_pua_icons(text: str) -> str:
    return strip_pua_icons(text)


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
        raw_name = node.name or node.inline_text or node.value
        name = strip_pua_icons(raw_name) if isinstance(raw_name, str) else raw_name
        if not name:
            return None
        row = {"role": node.role, "name": name}
        for key in ("url", "value", "checked", "selected", "expanded", "invalid"):
            value = getattr(node, key)
            if value is not None:
                row[key] = value
        if node.parent and node.parent.name:
            row["parent"] = {"role": node.parent.role, "name": strip_pua_icons(node.parent.name)}
        from utils.trace_compiler import find_parent_role, get_unique_anchor_in_container
        parent_container = find_parent_role(node)
        if parent_container:
            anchor = get_unique_anchor_in_container(parent_container, node.effective_name)
            if anchor:
                row["container"] = {"role": parent_container.role, "anchor": strip_pua_icons(anchor)}
        lm_node = find_parent_role(
            node,
            target_roles=('dialog', 'alertdialog', 'main', 'complementary', 'navigation', 'banner', 'contentinfo', 'region'),
        )
        if lm_node:
            lm_name = strip_pua_icons(getattr(lm_node, "effective_name", None) or getattr(lm_node, "name", None) or "")
            row["landmark"] = {"role": lm_node.role, "name": lm_name}
        return row

    def rows(snapshot):
        return [row for node in nodes(snapshot) if (row := semantic(node))]

    def rendered(raw):
        if not raw:
            return {"text": "", "controls": []}
        if isinstance(raw, dict):
            normalized = dict(raw)
            if not isinstance(normalized.get("controls"), list):
                normalized["controls"] = []
            if isinstance(normalized.get("text"), str):
                return normalized
            return {"text": "", "controls": normalized["controls"]}
        if "### Result" not in raw:
            if isinstance(raw, str) and raw.lstrip().startswith("{"):
                try:
                    parsed = json.loads(raw)
                except (json.JSONDecodeError, TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict) and isinstance(parsed.get("text"), str):
                    if not isinstance(parsed.get("controls"), list):
                        parsed["controls"] = []
                    return parsed
            return {"text": raw, "controls": []}
        result = json.JSONDecoder().raw_decode(raw.split("### Result", 1)[-1].lstrip())[0]
        if not isinstance(result, dict) or not isinstance(result.get("text"), str):
            raise ValueError("Rendered trace lacks actual observed text")
        if not isinstance(result.get("controls"), list):
            result["controls"] = []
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
    if observations.get("storage_state_path"):
        result["storage_state_path"] = observations["storage_state_path"]
    if observations.get("auth_state"):
        result["auth_state"] = observations["auth_state"]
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
            reload_entry: dict = {
                'sequence': record.sequence,
                'step_index': record.sequence,
                'action': 'reload',
                'target': {'role': 'document', 'name': record.before_url},
                'before_url': record.before_url,
                'after_url': record.after_url,
                'persistence_baseline': persistence[:20],
            }
            for _meta_k in ('network_fatal_errors', 'network_warnings', 'same_origin_mutations', 'portal_containers'):
                _meta_v = getattr(record, _meta_k, None)
                if _meta_v:
                    reload_entry[_meta_k] = list(_meta_v)
            result['actions'].append(_normalize_trace_step(reload_entry))
            continue
        if record.action.action == 'handle_dialog':
            dlg_entry: dict = {
                'sequence': record.sequence,
                'step_index': record.sequence,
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
            for _meta_k in ('network_fatal_errors', 'network_warnings', 'same_origin_mutations', 'portal_containers'):
                _meta_v = getattr(record, _meta_k, None)
                if _meta_v:
                    dlg_entry[_meta_k] = list(_meta_v)
            result['actions'].append(_normalize_trace_step(dlg_entry))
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
            target_role = record.target.get("role") or ""
            _cap_verified = record.target.get("captured_locator_verified")
            _is_cap_verified = _cap_verified is True or str(_cap_verified).strip().lower() == "true"
            _has_cap_loc = bool(record.target.get("captured_locator") or record.target.get("playwright_locator"))
            _cw_ref = record.target.get("click_wrapper_ref") or ""
            _cw_matched = [node for node in before if _cw_ref and node.ref == _cw_ref]

            tier1_ok = (
                len(matched) == 1
                and matched[0].role == target_role
                and (
                    matched[0].effective_name == target_name
                    or target_name in _ax_node_candidate_names(matched[0])
                    or (not matched[0].effective_name and target_name == matched[0].role)
                )
            )
            if tier1_ok:
                resolved_name = (
                    target_name
                    if target_name and target_name in _ax_node_candidate_names(matched[0])
                    else matched[0].effective_name
                )
                target = {"role": matched[0].role, "name": resolved_name}
            elif target_role and ((_is_cap_verified and _has_cap_loc) or _cw_matched):
                role_name_matches = [
                    node for node in before
                    if node.role == target_role
                    and (
                        node.effective_name == target_name
                        or target_name in _ax_node_candidate_names(node)
                    )
                ]
                resolved_name = (
                    role_name_matches[0].effective_name
                    if role_name_matches
                    else target_name
                )
                target = {"role": target_role, "name": resolved_name}
            else:
                raise ValueError("Action target is not bound to its observed AX state")
        for _cw_k in ("click_wrapper_ref", "click_wrapper_role", "click_wrapper_name"):
            if record.target.get(_cw_k):
                target[_cw_k] = record.target[_cw_k]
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
        if record.target.get("hittable_nth_index") is not None:
            target["hittable_nth_index"] = record.target["hittable_nth_index"]
        if target.get("role") == "combobox" and record.before_snapshot:
            _sib_combos = extract_sibling_combobox_options(record.before_snapshot)
            if _sib_combos:
                target["sibling_combobox_options"] = _sib_combos
                if ref_val and not target.get("ref"):
                    target["ref"] = ref_val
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
                if target.get("hittable_nth_index") is not None:
                    target["observed_index"] = int(target["hittable_nth_index"])
                else:
                    rec_obs_idx = record.target.get("observed_index")
                    rec_idx_int: int | None = None
                    if isinstance(rec_obs_idx, int) and not isinstance(rec_obs_idx, bool):
                        rec_idx_int = rec_obs_idx
                    elif isinstance(rec_obs_idx, str) and rec_obs_idx.strip().isdigit():
                        rec_idx_int = int(rec_obs_idx.strip())
                    if rec_idx_int is not None and 0 <= rec_idx_int < len(peers):
                        target["observed_index"] = rec_idx_int
                    else:
                        target["observed_index"] = peers.index(matched[0])
            if matched[0].parent and matched[0].parent.name:
                target["parent"] = {"role": matched[0].parent.role, "name": matched[0].parent.name}
            parent_container = find_parent_role(matched[0])
            if parent_container:
                anchor = get_unique_anchor_in_container(parent_container, matched[0].effective_name)
                if anchor:
                    target["container"] = {"role": parent_container.role, "anchor": anchor}
            landmark_node = find_parent_role(matched[0], target_roles=('dialog', 'alertdialog', 'navigation', 'region', 'main'))
            if landmark_node:
                lm_name = (getattr(landmark_node, "effective_name", None) or getattr(landmark_node, "name", None) or "").strip()
                if lm_name or landmark_node.role in ("main", "dialog", "alertdialog"):
                    target["landmark"] = {"role": landmark_node.role, "name": lm_name}
            if getattr(record, "portal_containers", None):
                strip_occluded_background_navigation_scope(target, active_overlay=True)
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
        step = {"sequence": record.sequence, "step_index": record.sequence, "action": record.action.action, "target": target,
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
            r_delta = difference(old["text"].splitlines(), new["text"].splitlines())
            old_regions = old.get("regions") if isinstance(old.get("regions"), dict) else None
            new_regions = new.get("regions") if isinstance(new.get("regions"), dict) else None
            old_blocks = old.get("blocks") if isinstance(old.get("blocks"), list) else []
            new_blocks = new.get("blocks") if isinstance(new.get("blocks"), list) else []
            if old_regions is not None or new_regions is not None:
                or_map = old_regions or {}
                nr_map = new_regions or {}
                by_region: dict[str, dict[str, list[str]]] = {}
                for rk in sorted(set(or_map.keys()) | set(nr_map.keys())):
                    rd = difference(or_map.get(rk) or [], nr_map.get(rk) or [])
                    if rd["added"] or rd["removed"]:
                        by_region[rk] = rd
                tgt_lm_role = ""
                if isinstance(target.get("landmark"), dict):
                    tgt_lm_role = str(target["landmark"].get("role") or "").strip().lower()
                tgt_name_low = strip_pua_icons(str(target.get("name") or "")).lower()
                tgt_block_id = ""
                if not tgt_lm_role and tgt_name_low and (old_blocks or new_blocks):
                    for blk in (old_blocks + new_blocks):
                        if not isinstance(blk, dict):
                            continue
                        b_lines = blk.get("lines") or []
                        if any(tgt_name_low in str(bl).lower() for bl in b_lines):
                            tgt_block_id = str(blk.get("id") or "")
                            if blk.get("landmark") and blk.get("landmark") != "other":
                                tgt_lm_role = str(blk.get("landmark"))
                            break
                if new.get("active_modal"):
                    r_delta["active_modal"] = True
                if by_region:
                    r_delta["by_region"] = by_region
                if tgt_lm_role or tgt_block_id:
                    r_delta["target_region"] = tgt_lm_role or tgt_block_id
                    # Separate delta lines in the interacted region/block vs unrelated sibling regions
                    same_lines: set[str] = set()
                    if tgt_lm_role and tgt_lm_role in nr_map:
                        same_lines.update(str(x) for x in (nr_map.get(tgt_lm_role) or []))
                    if tgt_lm_role and tgt_lm_role in or_map:
                        same_lines.update(str(x) for x in (or_map.get(tgt_lm_role) or []))
                    if tgt_block_id:
                        for blk in (old_blocks + new_blocks):
                            if isinstance(blk, dict) and str(blk.get("id") or "") == tgt_block_id:
                                same_lines.update(str(x) for x in (blk.get("lines") or []))
                    if same_lines:
                        r_delta["same_region_added"] = [ln for ln in r_delta["added"] if ln in same_lines][:10]
                        r_delta["other_region_added"] = [ln for ln in r_delta["added"] if ln not in same_lines][:10]
                        r_delta["same_region_removed"] = [ln for ln in r_delta["removed"] if ln in same_lines][:10]
                        r_delta["other_region_removed"] = [ln for ln in r_delta["removed"] if ln not in same_lines][:10]
            step["rendered_text_delta"] = r_delta
        if record.dialog_events:
            step["dialog_events"] = [d.model_dump() for d in record.dialog_events]
        if record.before_input_values:
            step["before_input_values"] = dict(record.before_input_values)
        if record.after_input_values:
            step["after_input_values"] = dict(record.after_input_values)
        if getattr(record, "before_control_states", None):
            step["before_control_states"] = [c.model_dump() for c in record.before_control_states]
        if getattr(record, "after_control_states", None):
            step["after_control_states"] = [c.model_dump() for c in record.after_control_states]
        if getattr(record, "observed_wait_ms", 0):
            step["observed_wait_ms"] = int(record.observed_wait_ms)
        if getattr(record, "transient_mutations", None):
            step["transient_mutations"] = list(record.transient_mutations)
        if getattr(record, "network_fatal_errors", None):
            step["network_fatal_errors"] = list(record.network_fatal_errors)
        if getattr(record, "network_warnings", None):
            step["network_warnings"] = list(record.network_warnings)
        if getattr(record, "same_origin_mutations", None):
            step["same_origin_mutations"] = list(record.same_origin_mutations)
        if getattr(record, "portal_containers", None):
            step["portal_containers"] = list(record.portal_containers)
        if getattr(record, "verified_locator", None):
            step["verified_locator"] = dict(record.verified_locator)
        if getattr(record, "verified_assertion_anchors", None):
            step["verified_assertion_anchors"] = list(record.verified_assertion_anchors)
        result["actions"].append(_normalize_trace_step(step))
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
    def _serialized_len(obj: dict) -> int:
        return len(json.dumps(obj, ensure_ascii=False))

    _INVARIANT_MARKERS = (
        "alert",
        "status",
        "aria-live",
        "aria-invalid",
        "aria-errormessage",
        "dialog",
        "portal",
        "validation",
        "error",
    )

    def _is_invariant_entry(item) -> bool:
        if isinstance(item, str):
            low = item.lower()
            return any(m in low for m in _INVARIANT_MARKERS)
        if isinstance(item, dict):
            role = str(item.get("role") or "").lower()
            if role in ("alert", "status", "dialog", "alertdialog"):
                return True
            if any(item.get(k) for k in ("aria-live", "aria-invalid", "aria-errormessage", "live", "invalid", "errormessage")):
                return True
            return any(_is_invariant_entry(v) for v in item.values() if isinstance(v, (str, dict)))
        if isinstance(item, list):
            return any(_is_invariant_entry(v) for v in item)
        return False

    def _cap_str(s: str, limit: int = 200) -> str:
        if len(s) <= limit:
            return s
        half = max(20, (limit - 23) // 2)
        return s[:half] + " ... [text compacted] ... " + s[-half:]

    def _prune_non_invariant_list(items: list, limit: int, cap_strings: bool = True) -> list:
        invariant = [x for x in items if _is_invariant_entry(x)]
        bulk = [x for x in items if not _is_invariant_entry(x)]
        if cap_strings:
            capped_bulk = []
            for x in bulk[:limit]:
                if isinstance(x, str):
                    capped_bulk.append(_cap_str(x, 200))
                elif isinstance(x, list):
                    capped_bulk.append([_cap_str(el, 200) if isinstance(el, str) else el for el in x])
                else:
                    capped_bulk.append(x)
            bulk = capped_bulk
        else:
            bulk = bulk[:limit]
        return invariant + bulk

    if _serialized_len(result) > max_characters:
        # Stage 1: Prune verbose baseline/record payloads while keeping action invariants intact.
        if "rendered_baseline" in result and isinstance(result["rendered_baseline"], list):
            result["rendered_baseline"] = result["rendered_baseline"][:40]
        if "observed_baseline" in result and isinstance(result["observed_baseline"], list):
            result["observed_baseline"] = result["observed_baseline"][:60]
        if "final_role_records" in result and isinstance(result["final_role_records"], list):
            result["final_role_records"] = result["final_role_records"][:60]

    if _serialized_len(result) > max_characters:
        # Stage 2: Drop non-essential baseline lists and cap decorative strings (<= 200 chars).
        if "rendered_baseline" in result:
            result["rendered_baseline"] = []
        if "observed_baseline" in result and isinstance(result["observed_baseline"], list):
            result["observed_baseline"] = result["observed_baseline"][:20]
        if "final_role_records" in result:
            result["final_role_records"] = []
        if isinstance(result.get("final_role_names"), list):
            result["final_role_names"] = _prune_non_invariant_list(result["final_role_names"], 40)
        if isinstance(result.get("final_observed_text_lines"), list):
            result["final_observed_text_lines"] = _prune_non_invariant_list(result["final_observed_text_lines"], 25)

    if _serialized_len(result) > max_characters:
        # Stage 3: Compact oversized snapshots and non-invariant delta lists while preserving
        # target, role, name, landmark, container, observed_index, control_states, live-region/dialog deltas,
        # and same-origin mutation network summaries.
        def compact_delta_value(value, list_limit: int = 10):
            """Bound individual non-invariant evidence strings and bulk delta rows."""
            if isinstance(value, str):
                return value if _is_invariant_entry(value) else _cap_str(value, 200)
            if isinstance(value, list):
                return [compact_delta_value(item, list_limit) for item in _prune_non_invariant_list(value, list_limit, cap_strings=False)]
            if isinstance(value, dict):
                return {key: compact_delta_value(item, list_limit) for key, item in value.items()}
            return value

        if isinstance(result.get("final_role_names"), list):
            result["final_role_names"] = _prune_non_invariant_list(result["final_role_names"], 20)
        if isinstance(result.get("final_observed_text_lines"), list):
            result["final_observed_text_lines"] = _prune_non_invariant_list(result["final_observed_text_lines"], 15)

        act_list = result.get("actions")
        if isinstance(act_list, list):
            for act_item in act_list:
                if not isinstance(act_item, dict):
                    continue
                tgt_ref = str((act_item.get("target") or {}).get("ref") or "").strip()
                pres_refs = {tgt_ref} if tgt_ref else None
                for snap_k in ("before_snapshot", "after_snapshot"):
                    s_val = act_item.get(snap_k)
                    if isinstance(s_val, str) and len(s_val) > 2000:
                        act_item[snap_k] = compact_ax_lines(
                            s_val,
                            keep_text=True,
                            max_siblings_per_container=6,
                            max_chars=2000,
                            preserve_refs=pres_refs,
                        )
                for delta_k in ("rendered_text_delta", "rendered_control_delta", "semantic_delta"):
                    d_val = act_item.get(delta_k)
                    if isinstance(d_val, dict):
                        act_item[delta_k] = compact_delta_value(d_val, list_limit=10)
        if isinstance(result.get("settled_semantic_delta"), dict):
            result["settled_semantic_delta"] = compact_delta_value(result["settled_semantic_delta"], list_limit=10)
        if isinstance(result.get("settled_rendered_text_delta"), dict):
            result["settled_rendered_text_delta"] = compact_delta_value(result["settled_rendered_text_delta"], list_limit=10)

    if _serialized_len(result) > max_characters:
        # Stage 4: Aggressive bulk pruning down to minimum non-invariant caps while keeping invariants intact.
        if isinstance(result.get("final_role_names"), list):
            result["final_role_names"] = _prune_non_invariant_list(result["final_role_names"], 10)
        if isinstance(result.get("final_observed_text_lines"), list):
            result["final_observed_text_lines"] = _prune_non_invariant_list(result["final_observed_text_lines"], 5)
        result.pop("duplicate_roles", None)
        result.pop("non_visible_targets", None)
        act_list = result.get("actions")
        if isinstance(act_list, list):
            for act_item in act_list:
                if not isinstance(act_item, dict):
                    continue
                act_item.pop("network_warnings", None)
                # Drop raw snapshot strings once structured deltas exist so dense SPAs stay under budget
                if act_item.get("semantic_delta") or act_item.get("rendered_text_delta"):
                    act_item.pop("before_snapshot", None)
                    act_item.pop("after_snapshot", None)
                t_muts = act_item.get("transient_mutations")
                if isinstance(t_muts, list):
                    act_item["transient_mutations"] = [
                        m for m in t_muts
                        if isinstance(m, dict) and (m.get("is_live_region") or m.get("aria_invalid") or m.get("aria_errormessage"))
                    ]
                for delta_k in ("rendered_text_delta", "rendered_control_delta", "semantic_delta"):
                    d_val = act_item.get(delta_k)
                    if isinstance(d_val, dict):
                        for dk, dv in list(d_val.items()):
                            if isinstance(dv, list):
                                d_val[dk] = _prune_non_invariant_list(dv, 5)

    # Stage 5 (always-on for dense control snapshots): delta-only control-state compaction
    act_list_all = result.get("actions")
    if isinstance(act_list_all, list):
        for act_item in act_list_all:
            if not isinstance(act_item, dict):
                continue
            b_cs = act_item.get("before_control_states")
            a_cs = act_item.get("after_control_states")
            if isinstance(b_cs, list) or isinstance(a_cs, list):
                kb, ka = compact_control_states_delta(
                    b_cs if isinstance(b_cs, list) else None,
                    a_cs if isinstance(a_cs, list) else None,
                    target=act_item.get("target") if isinstance(act_item.get("target"), dict) else None,
                    action_kind=str(act_item.get("action") or ""),
                )
                if isinstance(b_cs, list):
                    act_item["before_control_states"] = kb
                if isinstance(a_cs, list):
                    act_item["after_control_states"] = ka

    if _serialized_len(result) > max_characters:
        act_list = result.get("actions")
        if isinstance(act_list, list):
            for act_item in act_list:
                if not isinstance(act_item, dict):
                    continue
                # Deduplicate and bound repetitive live-region transient_mutations per step
                t_muts = act_item.get("transient_mutations")
                if isinstance(t_muts, list) and len(t_muts) > 20:
                    seen_tm: set[tuple[str, str, str]] = set()
                    priority_tm: list[dict] = []
                    other_tm: list[dict] = []
                    for tm in t_muts:
                        if not isinstance(tm, dict):
                            continue
                        tm_role = str(tm.get("role") or "").lower()
                        tm_kind = str(tm.get("kind") or "")
                        tm_txt = _cap_str(str(tm.get("text") or ""), 180)
                        sig = (tm_kind, tm_role, tm_txt)
                        if sig in seen_tm:
                            continue
                        seen_tm.add(sig)
                        entry = dict(tm)
                        entry["text"] = tm_txt
                        if tm_role in ("alert", "alertdialog", "dialog") or tm.get("aria_invalid") or tm.get("aria_errormessage"):
                            priority_tm.append(entry)
                        else:
                            other_tm.append(entry)
                    act_item["transient_mutations"] = (priority_tm + other_tm)[:20]

    if _serialized_len(result) > max_characters:
        # Progressive fallback pruning before raising CompactionOverflowError:
        # Level 1: Shrink semantic_delta / rendered_text_delta / rendered_control_delta lists on all steps to [:3]
        act_list = result.get("actions")
        if isinstance(act_list, list):
            for act_item in act_list:
                if not isinstance(act_item, dict):
                    continue
                for delta_k in ("rendered_text_delta", "rendered_control_delta", "semantic_delta"):
                    d_val = act_item.get(delta_k)
                    if isinstance(d_val, dict):
                        for dk, dv in list(d_val.items()):
                            if isinstance(dv, list):
                                d_val[dk] = _prune_non_invariant_list(dv, 3)

    if _serialized_len(result) > max_characters:
        # Level 2: Drop non-final intermediate semantic_delta / rendered_control_delta (keep final step & all URLs/targets/dialogs)
        act_list = result.get("actions")
        if isinstance(act_list, list) and len(act_list) > 1:
            for act_item in act_list[:-1]:
                if not isinstance(act_item, dict):
                    continue
                act_item.pop("semantic_delta", None)
                act_item.pop("rendered_control_delta", None)

    if _serialized_len(result) > max_characters:
        # Level 3: Drop non-final before/after control states that have no active modal/dialog and trim top-level text summaries
        act_list = result.get("actions")
        if isinstance(act_list, list) and len(act_list) > 1:
            for act_item in act_list[:-1]:
                if not isinstance(act_item, dict):
                    continue
                if not act_item.get("dialog_events"):
                    act_item.pop("before_control_states", None)
                    act_item.pop("after_control_states", None)
                    act_item.pop("before_input_values", None)
                    act_item.pop("after_input_values", None)
        if isinstance(result.get("final_observed_text_lines"), list):
            result["final_observed_text_lines"] = result["final_observed_text_lines"][:5]
        if isinstance(result.get("final_role_names"), list):
            result["final_role_names"] = result["final_role_names"][:5]

    final_len = _serialized_len(result)
    if final_len > max_characters:
        breakdown = {"controls": 0, "live_regions": 0, "mutations": 0, "network": 0, "other": 0}
        has_dialog = False
        max_step_idx: int | None = None
        for act_item in (result.get("actions") or []):
            if not isinstance(act_item, dict):
                continue
            seq = act_item.get("step_index") if act_item.get("step_index") is not None else act_item.get("sequence")
            if isinstance(seq, int):
                max_step_idx = seq
            breakdown["controls"] += len(json.dumps(act_item.get("before_control_states") or [], ensure_ascii=False))
            breakdown["controls"] += len(json.dumps(act_item.get("after_control_states") or [], ensure_ascii=False))
            t_muts = act_item.get("transient_mutations") or []
            breakdown["live_regions"] += len(json.dumps(t_muts, ensure_ascii=False))
            if any(isinstance(m, dict) and str(m.get("role") or "").lower() in ("dialog", "alertdialog") for m in t_muts):
                has_dialog = True
            if act_item.get("dialog_events"):
                has_dialog = True
                breakdown["live_regions"] += len(json.dumps(act_item.get("dialog_events"), ensure_ascii=False))
            breakdown["mutations"] += len(json.dumps(act_item.get("same_origin_mutations") or [], ensure_ascii=False))
            breakdown["network"] += len(json.dumps(act_item.get("network_fatal_errors") or [], ensure_ascii=False))
        known_sum = breakdown["controls"] + breakdown["live_regions"] + breakdown["mutations"] + breakdown["network"]
        breakdown["other"] = max(0, final_len - known_sum)
        rec_scope = "dialog" if has_dialog else ("main" if breakdown["controls"] > 0 or breakdown["live_regions"] > 0 else "step_delta_only")
        raise CompactionOverflowError(
            f"Scoped workflow evidence ({final_len} chars) exceeds synthesis context budget ({max_characters} chars); refine observation scope ({rec_scope}) before generation",
            step_index=max_step_idx,
            current_chars=final_len,
            max_characters=max_characters,
            protected_breakdown=breakdown,
            recommended_scope=rec_scope,
        )
    if result.get("actions"):
        result["actions"] = [_normalize_trace_step(a) for a in result["actions"]]
    return result
