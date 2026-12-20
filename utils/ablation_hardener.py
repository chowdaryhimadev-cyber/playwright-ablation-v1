"""Deterministic Snapshot Delta Oracle & RIPR Ablation Hardener.

Prevents non-discriminating static assertions before Playwright execution
and classifies surviving ablation mutants into INPUT_GAP vs ASSERTION_GAP.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from schemas.test_plan_ir import is_volatile_assertion_text
from utils.pipeline_contracts import AblationGapClass, AblationHardeningContext, DifferentialWitness

__all__ = [
    "AXLineSignature",
    "SnapshotDeltaOracle",
    "DifferentialAblationOracle",
    "parse_ax_signatures",
    "synthesize_step_diff_witnesses",
    "classify_ablation_survivor",
    "is_volatile_assertion_text",
]

_AX_LINE_RE = re.compile(
    r'^\s*-\s*(?P<role>[a-zA-Z0-9_-]+)(?:\s+"(?P<name>(?:[^"\\]|\\.)*)")?(?:\s*\[[^\]]*\])*(?::\s*(?P<inline>.*))?$'
)
_FILTER_PROP_RE = re.compile(r"(?:filter|search|query|find|lookup)", re.I)


@dataclass(frozen=True)
class AXLineSignature:
    role: str
    name: str
    inline: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.role.lower(), self.name.strip().lower())


def parse_ax_signatures(snapshot: str | None) -> list[AXLineSignature]:
    """Lightweight deterministic AX line extractor for snapshot delta analysis."""
    if not snapshot:
        return []
    out: list[AXLineSignature] = []
    for raw_line in str(snapshot).splitlines():
        m = _AX_LINE_RE.match(raw_line)
        if not m:
            continue
        role = (m.group("role") or "").strip().lower()
        name = (m.group("name") or "").replace('\\"', '"').strip()
        inline = (m.group("inline") or "").strip()
        if role:
            out.append(AXLineSignature(role=role, name=name, inline=inline))
    return out


class SnapshotDeltaOracle:
    """Pre-emission static equivalence checker comparing initial vs final AX states."""

    def __init__(self, initial_snapshot: str | None, final_snapshot: str | None) -> None:
        self.initial_raw = str(initial_snapshot or "")
        self.final_raw = str(final_snapshot or "")
        self.initial_lower = self.initial_raw.lower()
        self.final_lower = self.final_raw.lower()

        self.initial_nodes = parse_ax_signatures(self.initial_raw)
        self.final_nodes = parse_ax_signatures(self.final_raw)

        self.initial_role_names: set[tuple[str, str]] = {
            n.key for n in self.initial_nodes if n.name
        }
        self.final_role_names: set[tuple[str, str]] = {
            n.key for n in self.final_nodes if n.name
        }

    def is_preexisting_node(self, role: str | None, name: str | None) -> bool:
        """True if (role, name) was already visible before any workflow action ran."""
        if not role or not name:
            return False
        return (role.strip().lower(), name.strip().lower()) in self.initial_role_names

    def is_preexisting_text(self, text: str | None) -> bool:
        """True if substring was already present in the initial pre-action snapshot."""
        if not text:
            return False
        return text.strip().lower() in self.initial_lower

    def should_use_value_readback(
        self,
        *,
        value: str,
        target_property: str | None,
        was_created_earlier: bool,
    ) -> bool:
        """Route filled inputs/filters to TO_HAVE_VALUE instead of static TO_BE_VISIBLE."""
        if not target_property:
            return False
        if _FILTER_PROP_RE.search(target_property):
            return True
        if self.is_preexisting_text(value) or was_created_earlier:
            return True
        val_low = (value or "").strip().lower()
        if val_low and self.final_nodes:
            _INPUT_ROLES = {"textbox", "searchbox", "spinbutton", "combobox"}
            in_non_input = any(
                n.role not in _INPUT_ROLES
                and (val_low in (n.name or "").lower() or val_low in (n.inline or "").lower())
                for n in self.final_nodes
            )
            if not in_non_input:
                return True
        return False

    def disappeared_row_texts(self, limit: int = 5) -> list[str]:
        """Deterministic list of row/listitem/cell labels removed by filtering or deletion."""
        row_roles = {"row", "listitem", "treeitem", "option"}
        final_rows = {
            (n.role, n.name or n.inline)
            for n in self.final_nodes
            if n.role in row_roles and (n.name or n.inline)
        }
        removed: list[str] = []
        seen: set[str] = set()
        for n in self.initial_nodes:
            if n.role not in row_roles:
                continue
            label = (n.name or n.inline).strip()
            if not label or len(label) < 4 or is_volatile_assertion_text(label):
                continue
            if (n.role, label) not in final_rows and label.lower() not in seen:
                seen.add(label.lower())
                removed.append(label)
                if len(removed) >= limit:
                    break
        return removed

    def newly_appeared_texts(self, limit: int = 8) -> list[str]:
        """Deterministic list of newly appeared meaningful node labels in final_snap."""
        appeared: list[str] = []
        seen: set[str] = set()
        for n in self.final_nodes:
            if n.role in ("generic", "none", "group") and not n.name:
                continue
            label = (n.name or n.inline).strip()
            if not label or len(label) < 3 or is_volatile_assertion_text(label):
                continue
            if n.key not in self.initial_role_names and label.lower() not in self.initial_lower:
                if label.lower() not in seen:
                    seen.add(label.lower())
                    appeared.append(label)
                    if len(appeared) >= limit:
                        break
        return appeared

    def has_observable_state_delta(self) -> bool:
        """True if the final AX tree measurably differs from the initial AX tree."""
        if not self.initial_raw or not self.final_raw:
            return True
        return (
            self.initial_raw.strip() != self.final_raw.strip()
            and (
                bool(self.disappeared_row_texts(limit=1))
                or bool(self.newly_appeared_texts(limit=1))
                or self.initial_nodes != self.final_nodes
            )
        )


_ROW_ROLES = frozenset({"row", "listitem", "treeitem", "option"})


class DifferentialAblationOracle:
    """Compares a normal final state against the ablated (action-neutralized) final state.

    Modeled on targeted-mutation: only states where normal != ablated can pin an assertion.
    """

    def __init__(self, normal_observation: Mapping[str, Any], ablated_observation: Mapping[str, Any]) -> None:
        self.normal = dict(normal_observation or {})
        self.ablated = dict(ablated_observation or {})
        self.normal_url = str(self.normal.get("url") or "")
        self.ablated_url = str(self.ablated.get("url") or "")
        self.normal_inputs = dict(self.normal.get("input_states") or {})
        self.ablated_inputs = dict(self.ablated.get("input_states") or {})
        self.normal_nodes = parse_ax_signatures(str(self.normal.get("aria_snapshot") or ""))
        self.ablated_nodes = parse_ax_signatures(str(self.ablated.get("aria_snapshot") or ""))
        self._has_inputs = "input_states" in self.normal

    def has_causal_delta(self) -> bool:
        if self.normal_url and self.ablated_url and self.normal_url != self.ablated_url:
            return True
        if self._has_inputs and self.normal_inputs != self.ablated_inputs:
            return True
        return self.normal_nodes != self.ablated_nodes

    def extract_witnesses(self, limit: int = 4) -> list[DifferentialWitness]:
        out: list[DifferentialWitness] = []

        if self.normal_url and self.ablated_url and self.normal_url != self.ablated_url:
            out.append(DifferentialWitness(
                kind="to_have_url",
                expected_value=self.normal_url,
                rationale=f"normal run ends at {self.normal_url!r}, ablated run at {self.ablated_url!r}",
            ))

        for key, st in self.normal_inputs.items():
            if not isinstance(st, Mapping):
                continue
            ab = self.ablated_inputs.get(key) or {}
            ab = ab if isinstance(ab, Mapping) else {}
            n_val = str(st.get("value") or "")
            if n_val and n_val != str(ab.get("value") or ""):
                out.append(DifferentialWitness(
                    kind="to_have_value",
                    target_role=str(st.get("role") or ""),
                    target_name=str(key),
                    expected_value=n_val,
                    rationale="input value differs between normal and ablated runs",
                ))
            elif st.get("checked") is True and ab.get("checked") is not True:
                out.append(DifferentialWitness(
                    kind="to_be_checked",
                    target_role=str(st.get("role") or ""),
                    target_name=str(key),
                    rationale="checked state differs between normal and ablated runs",
                ))

        normal_keys = {n.key for n in self.normal_nodes if n.name}
        ablated_keys = {n.key for n in self.ablated_nodes if n.name}

        for n in self.ablated_nodes:
            label = (n.name or n.inline).strip()
            if n.role in _ROW_ROLES and label and n.key not in normal_keys:
                out.append(DifferentialWitness(
                    kind="not_to_be_visible",
                    target_role=n.role,
                    target_name=label,
                    expected_value=label,
                    rationale="item present only when the action is ablated (removed/filtered in normal run)",
                ))

        for n in self.normal_nodes:
            if not n.name or len(n.name) < 3:
                continue
            if n.role in ("generic", "none", "group", "presentation"):
                continue
            if n.key not in ablated_keys:
                out.append(DifferentialWitness(
                    kind="to_contain_text",
                    target_role=n.role,
                    target_name=n.name,
                    expected_value=n.name,
                    rationale="label present only when the action actually ran",
                ))

        seen: set[tuple[str, str, str]] = set()
        uniq: list[DifferentialWitness] = []
        for w in out:
            if (w.expected_value and is_volatile_assertion_text(w.expected_value)) or (
                w.target_name and is_volatile_assertion_text(w.target_name)
            ):
                continue
            k = (w.kind, w.target_name.lower(), w.expected_value.lower())
            if k in seen:
                continue
            seen.add(k)
            uniq.append(w)
            if len(uniq) >= limit:
                break
        return uniq


_PROP_SUFFIX_RE = re.compile(
    r"(?:Checkbox|Radio|Switch|Combobox|Listbox|Select|Button|Textbox|Searchbox|Input|Tab|Option|Link|Slider|Spinbutton)$"
)
_GENERIC_TEXT_NOISE = frozenset({
    "ok", "yes", "no", "cancel", "close", "save", "submit", "loading", "loading...", "back", "next", "previous",
})
_LIVE_ROLES = frozenset({"status", "alert"})
_ARIA_TOGGLE_ATTRS: tuple[tuple[str, str], ...] = (
    ("aria_selected", "aria-selected"),
    ("aria_expanded", "aria-expanded"),
    ("aria_pressed", "aria-pressed"),
)


def _is_volatile_witness(w: DifferentialWitness) -> bool:
    if w.expected_value and is_volatile_assertion_text(w.expected_value):
        return True
    if w.target_name and is_volatile_assertion_text(w.target_name):
        return True
    return False


def _prop_stem_tokens(prop_name: str) -> list[str]:
    stem = _PROP_SUFFIX_RE.sub("", prop_name or "")
    return [t.lower() for t in re.findall(r"[A-Za-z][a-z0-9]*|\d+", stem) if len(t) >= 2]


def _action_step_index(act: Mapping[str, Any], fallback_idx: int) -> int:
    s_idx = act.get("step_index")
    if isinstance(s_idx, int) and not isinstance(s_idx, bool):
        return s_idx
    seq = act.get("sequence")
    if isinstance(seq, int) and not isinstance(seq, bool):
        return seq
    return fallback_idx


def _match_action_for_mutation(
    mutation: Mapping[str, Any],
    actions: Sequence[Mapping[str, Any]],
) -> tuple[int | None, Mapping[str, Any] | None]:
    if not actions:
        return None, None
    raw_m_step = mutation.get("step_index")
    m_step = raw_m_step if isinstance(raw_m_step, int) and not isinstance(raw_m_step, bool) else None
    m_prop = str(mutation.get("target_property") or "").strip()
    m_kind = str(mutation.get("action_kind") or "").strip().lower()
    prop_tokens = _prop_stem_tokens(m_prop) if (m_prop and m_prop != "page") else []

    best_score = -1
    best_dist = 10**9
    best_idx: int | None = None
    best_act: Mapping[str, Any] | None = None

    for i, act in enumerate(actions):
        if not isinstance(act, Mapping):
            continue
        a_step = _action_step_index(act, i)
        tgt = act.get("target") if isinstance(act.get("target"), Mapping) else {}
        t_name = str(tgt.get("name") or "").strip().lower()
        a_kind = str(act.get("action") or "").strip().lower()

        name_tokens = [t for t in re.findall(r"[a-z0-9]+", t_name) if len(t) >= 2]
        prop_match = bool(
            prop_tokens
            and name_tokens
            and (
                "".join(prop_tokens) == "".join(name_tokens)
                or set(prop_tokens) <= set(name_tokens)
                or set(name_tokens) <= set(prop_tokens)
            )
        )
        kind_compat = (
            not m_kind
            or m_kind == a_kind
            or (m_kind in ("fill", "press_sequentially") and a_kind == "type")
            or (m_kind == "select_option" and a_kind == "select")
            or (m_kind in ("check", "uncheck") and a_kind == "click")
        )
        step_match = m_step is not None and a_step == m_step

        score = 0
        if step_match and (prop_match or not prop_tokens):
            score = 5
        elif prop_match and kind_compat:
            score = 4
        elif prop_match:
            score = 3
        elif step_match and kind_compat:
            score = 2
        elif step_match:
            score = 1
        elif m_step is not None and 1 <= m_step <= len(actions) and i == (m_step - 1):
            score = 1 if kind_compat else 0

        if score <= 0:
            continue
        dist = abs(a_step - m_step) if m_step is not None else i
        if score > best_score or (score == best_score and dist < best_dist):
            best_score = score
            best_dist = dist
            best_idx = a_step
            best_act = act

    return best_idx, best_act


def _extract_step_live_texts(snapshot: str, transient_mutations: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    if isinstance(transient_mutations, Sequence) and not isinstance(transient_mutations, (str, bytes)):
        for tm in transient_mutations:
            if not isinstance(tm, Mapping):
                continue
            role = str(tm.get("role") or "").strip().lower()
            is_live = bool(tm.get("is_live_region") or tm.get("aria_live") or role in _LIVE_ROLES)
            if not is_live:
                continue
            txt = str(tm.get("after_text") or tm.get("text") or tm.get("value") or "").strip()
            if txt and len(txt) >= 3 and txt.lower() not in seen:
                seen.add(txt.lower())
                out.append((role or "status", txt))
    for n in parse_ax_signatures(snapshot):
        if n.role in _LIVE_ROLES:
            txt = (n.name or n.inline).strip()
            if txt and len(txt) >= 3 and txt.lower() not in seen:
                seen.add(txt.lower())
                out.append((n.role, txt))
    return out


def synthesize_step_diff_witnesses(
    survived_mutations: Sequence[Mapping[str, Any]],
    compact_trace: Mapping[str, Any],
    *,
    limit_per_mutation: int = 4,
) -> list[DifferentialWitness]:
    """Deterministically synthesize non-volatile DifferentialWitness entries from step-k trace diffs."""
    if not survived_mutations or not isinstance(compact_trace, Mapping):
        return []
    actions = [a for a in (compact_trace.get("actions") or []) if isinstance(a, Mapping)]
    if not actions:
        return []

    all_witnesses: list[DifferentialWitness] = []
    global_seen: set[tuple[str, str, str, str, int | None]] = set()

    for mut in survived_mutations:
        if not isinstance(mut, Mapping):
            continue
        verdict_val = str(mut.get("classification") or mut.get("verdict") or "survived").strip().lower()
        if verdict_val not in ("survived", ""):
            continue

        matched_step_idx, act = _match_action_for_mutation(mut, actions)
        if act is None:
            continue

        m_prop = str(mut.get("target_property") or "").strip()
        if m_prop == "page":
            m_prop = ""
        w_step_idx = matched_step_idx if matched_step_idx is not None else _action_step_index(act, 0)
        tgt = act.get("target") if isinstance(act.get("target"), Mapping) else {}
        t_name = str(tgt.get("name") or "").strip()
        t_role = str(tgt.get("role") or "").strip().lower()
        act_val = str(act.get("value") or act.get("text") or act.get("option_value") or "").strip()

        step_candidates: list[DifferentialWitness] = []

        # 1. Mutation-level ablated_observation (if runtime captured it)
        ab_obs = mut.get("ablated_observation")
        if isinstance(ab_obs, Mapping) and ab_obs:
            norm_obs = {
                "url": str(act.get("after_url") or compact_trace.get("final_url") or ""),
                "aria_snapshot": str(act.get("after_snapshot") or ""),
                "input_states": {
                    k: {"value": str(v or ""), "role": t_role or "textbox"}
                    for k, v in (act.get("after_input_values") or {}).items()
                    if isinstance(k, str)
                } if isinstance(act.get("after_input_values"), Mapping) else {},
            }
            for dw in DifferentialAblationOracle(norm_obs, ab_obs).extract_witnesses(limit=limit_per_mutation):
                step_candidates.append(
                    DifferentialWitness(
                        kind=dw.kind,
                        target_role=dw.target_role,
                        target_name=dw.target_name,
                        target_property=dw.target_property or (m_prop if dw.target_name.lower() == t_name.lower() else ""),
                        expected_value=dw.expected_value,
                        rationale=dw.rationale,
                        step_index=w_step_idx,
                        attribute_name=dw.attribute_name,
                    )
                )

        # 2. before_url vs after_url transition
        b_url = str(act.get("before_url") or "").strip()
        a_url = str(act.get("after_url") or "").strip()
        if b_url and a_url and b_url != a_url:
            step_candidates.append(
                DifferentialWitness(
                    kind="to_have_url",
                    expected_value=a_url,
                    rationale=f"step {w_step_idx} navigated from {b_url!r} to {a_url!r}",
                    step_index=w_step_idx,
                )
            )

        # 3. before_control_states vs after_control_states (checked, ARIA toggles, dom_value/selected_label)
        b_cs = [c for c in (act.get("before_control_states") or []) if isinstance(c, Mapping)]
        a_cs = [c for c in (act.get("after_control_states") or []) if isinstance(c, Mapping)]
        b_by_key = {str(c.get("key") or "").strip(): c for c in b_cs if c.get("key")}
        b_by_sig = {
            (
                str(c.get("role") or "").strip().lower(),
                str(c.get("accessible_name") or c.get("name") or "").strip().lower(),
                str(c.get("container_name") or "").strip().lower(),
            ): c
            for c in b_cs
        }
        prop_tokens = _prop_stem_tokens(m_prop)
        for ac in a_cs:
            c_key = str(ac.get("key") or "").strip()
            c_role = str(ac.get("role") or "").strip().lower()
            c_name = str(ac.get("accessible_name") or ac.get("name") or "").strip()
            c_cname = str(ac.get("container_name") or "").strip().lower()
            bc = b_by_key.get(c_key) if c_key else None
            if bc is None:
                bc = b_by_sig.get((c_role, c_name.lower(), c_cname))

            c_name_tokens = [t for t in re.findall(r"[a-z0-9]+", c_name.lower()) if len(t) >= 2]
            matches_action_target = bool(
                (t_name and c_name.lower() == t_name.lower() and (not t_role or c_role == t_role))
                or (prop_tokens and c_name_tokens and set(prop_tokens) <= set(c_name_tokens))
            )
            c_prop = m_prop if matches_action_target else ""

            # When before_control_states is empty, require positive identity match to avoid cross-contamination
            a_dv = str(ac.get("dom_value") or "").strip()
            a_sl = str(ac.get("selected_label") or "").strip()
            if bc is None and not b_cs:
                positive_id = matches_action_target or (
                    bool(act_val) and (a_dv == act_val or a_sl.lower() == act_val.lower())
                )
                if not positive_id:
                    continue

            # Checked / aria_checked
            b_chk = bc.get("checked") if bc else None
            a_chk = ac.get("checked")
            b_aria_chk = str(bc.get("aria_checked") or "").strip().lower() if bc else ""
            a_aria_chk = str(ac.get("aria_checked") or "").strip().lower()
            if a_chk is True and b_chk is not True and c_name:
                step_candidates.append(
                    DifferentialWitness(
                        kind="to_be_checked",
                        target_role=c_role or "checkbox",
                        target_name=c_name,
                        target_property=c_prop,
                        rationale=f"control {c_name!r} became checked at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )
            elif a_aria_chk in ("true", "false", "mixed") and a_aria_chk != b_aria_chk and c_name:
                if a_aria_chk == "true" and c_role in ("checkbox", "radio", "switch"):
                    step_candidates.append(
                        DifferentialWitness(
                            kind="to_be_checked",
                            target_role=c_role,
                            target_name=c_name,
                            target_property=c_prop,
                            rationale=f"control {c_name!r} aria-checked transitioned to true at step {w_step_idx}",
                            step_index=w_step_idx,
                        )
                    )
                else:
                    step_candidates.append(
                        DifferentialWitness(
                            kind="to_have_attribute",
                            target_role=c_role,
                            target_name=c_name,
                            target_property=c_prop,
                            attribute_name="aria-checked",
                            expected_value=a_aria_chk,
                            rationale=f"control {c_name!r} aria-checked={a_aria_chk!r} at step {w_step_idx}",
                            step_index=w_step_idx,
                        )
                    )

            # Other ARIA toggles
            for field_name, attr_name in _ARIA_TOGGLE_ATTRS:
                a_av = str(ac.get(field_name) or "").strip().lower()
                b_av = str(bc.get(field_name) or "").strip().lower() if bc else ""
                if a_av in ("true", "false", "mixed") and a_av != b_av and c_name:
                    step_candidates.append(
                        DifferentialWitness(
                            kind="to_have_attribute",
                            target_role=c_role,
                            target_name=c_name,
                            target_property=c_prop,
                            attribute_name=attr_name,
                            expected_value=a_av,
                            rationale=f"control {c_name!r} {attr_name}={a_av!r} at step {w_step_idx}",
                            step_index=w_step_idx,
                        )
                    )

            # dom_value / selected_label transitions
            b_dv = str(bc.get("dom_value") or "").strip() if bc else ""
            b_sl = str(bc.get("selected_label") or "").strip() if bc else ""
            if a_dv and a_dv != b_dv and c_role in ("textbox", "searchbox", "combobox", "listbox", "spinbutton", "slider"):
                step_candidates.append(
                    DifferentialWitness(
                        kind="to_have_value",
                        target_role=c_role,
                        target_name=c_name,
                        target_property=c_prop,
                        expected_value=a_dv,
                        rationale=f"control {c_name or c_prop!r} dom_value changed to {a_dv!r} at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )
            elif a_sl and a_sl != b_sl and c_role in ("combobox", "listbox"):
                step_candidates.append(
                    DifferentialWitness(
                        kind="to_contain_text",
                        target_role=c_role,
                        target_name=c_name,
                        target_property=c_prop,
                        expected_value=a_sl,
                        rationale=f"control {c_name or c_prop!r} selected_label changed to {a_sl!r} at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )

        # 4. before_input_values vs after_input_values
        b_iv = act.get("before_input_values") if isinstance(act.get("before_input_values"), Mapping) else {}
        a_iv = act.get("after_input_values") if isinstance(act.get("after_input_values"), Mapping) else {}
        for k, v in a_iv.items():
            sv = str(v or "").strip()
            bv = str(b_iv.get(k) or "").strip()
            if sv and sv != bv:
                step_candidates.append(
                    DifferentialWitness(
                        kind="to_have_value",
                        target_role=t_role or "textbox",
                        target_name=str(k),
                        target_property=m_prop if (m_prop and t_name.lower() == str(k).lower()) else "",
                        expected_value=sv,
                        rationale=f"input {k!r} value changed to {sv!r} at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )

        # 5. Live-region / status / row removals / rendered & semantic text deltas
        b_snap = str(act.get("before_snapshot") or "")
        a_snap = str(act.get("after_snapshot") or "")
        b_live_set = {txt.lower() for _, txt in _extract_step_live_texts(b_snap, None)}
        for lr_role, lr_txt in _extract_step_live_texts(a_snap, act.get("transient_mutations")):
            if lr_txt.lower() not in b_live_set and lr_txt.lower() not in _GENERIC_TEXT_NOISE:
                step_candidates.append(
                    DifferentialWitness(
                        kind="to_contain_text",
                        target_role=lr_role,
                        target_name=lr_txt,
                        expected_value=lr_txt,
                        rationale=f"live-region/status text {lr_txt!r} observed at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )

        if b_snap and a_snap and b_snap != a_snap:
            step_oracle = SnapshotDeltaOracle(b_snap, a_snap)
            for disp_lbl in step_oracle.disappeared_row_texts(limit=limit_per_mutation):
                step_candidates.append(
                    DifferentialWitness(
                        kind="not_to_be_visible",
                        target_role="row",
                        target_name=disp_lbl,
                        expected_value=disp_lbl,
                        rationale=f"row/item {disp_lbl!r} disappeared at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )
            for app_lbl in step_oracle.newly_appeared_texts(limit=limit_per_mutation):
                if app_lbl.lower() == t_name.lower() or app_lbl.lower() in _GENERIC_TEXT_NOISE:
                    continue
                step_candidates.append(
                    DifferentialWitness(
                        kind="to_contain_text",
                        target_role="text",
                        target_name=app_lbl,
                        expected_value=app_lbl,
                        rationale=f"text {app_lbl!r} appeared at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )

        sem_delta = act.get("semantic_delta")
        if isinstance(sem_delta, Mapping):
            for added_node in (sem_delta.get("added") or []):
                if not isinstance(added_node, Mapping):
                    continue
                n_role = str(added_node.get("role") or "").strip().lower()
                n_name = str(added_node.get("name") or "").strip()
                if (
                    not n_name
                    or len(n_name) < 3
                    or n_role in ("generic", "none", "group", "presentation")
                    or n_name.lower() in _GENERIC_TEXT_NOISE
                    or n_name.lower() == t_name.lower()
                    or (b_snap and n_name.lower() in b_snap.lower())
                ):
                    continue
                step_candidates.append(
                    DifferentialWitness(
                        kind="to_contain_text",
                        target_role=n_role or "text",
                        target_name=n_name,
                        expected_value=n_name,
                        rationale=f"semantic node {n_name!r} added at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )

        rtd = act.get("rendered_text_delta")
        if isinstance(rtd, Mapping):
            for added_line in (rtd.get("added") or []):
                if not isinstance(added_line, str):
                    continue
                txt = added_line.strip()
                if (
                    not txt
                    or len(txt) < 3
                    or txt.lower() in _GENERIC_TEXT_NOISE
                    or txt.lower() == t_name.lower()
                    or (b_snap and txt.lower() in b_snap.lower())
                ):
                    continue
                step_candidates.append(
                    DifferentialWitness(
                        kind="to_contain_text",
                        target_role="text",
                        target_name=txt,
                        expected_value=txt,
                        rationale=f"rendered text {txt!r} added at step {w_step_idx}",
                        step_index=w_step_idx,
                    )
                )

        step_emitted = 0
        for w in step_candidates:
            if _is_volatile_witness(w):
                continue
            dedup_key = (w.kind, w.target_name.lower(), w.expected_value.lower(), w.attribute_name.lower(), w.step_index)
            if dedup_key in global_seen:
                continue
            global_seen.add(dedup_key)
            all_witnesses.append(w)
            step_emitted += 1
            if step_emitted >= limit_per_mutation:
                break

    return all_witnesses


def classify_ablation_survivor(
    report: Mapping[str, Any],
    *,
    initial_snapshot: str | None,
    final_snapshot: str | None,
    attempt: int = 1,
    max_attempts: int = 2,
    normal_observation: Mapping[str, Any] | None = None,
    compact_trace: Mapping[str, Any] | None = None,
    survived_mutations: Sequence[Mapping[str, Any]] | None = None,
) -> AblationHardeningContext:
    """RIPR disambiguation for a SURVIVED ablation report."""
    verdict = str(report.get("verdict") or "").strip().upper()
    eff_survived = (
        list(survived_mutations)
        if survived_mutations is not None
        else [m for m in (report.get("survived_mutations") or []) if isinstance(m, Mapping)]
    )
    if verdict == "KILLED" and not eff_survived:
        return AblationHardeningContext.from_report(
            report,
            AblationGapClass.KILLED,
            attempt=attempt,
            max_attempts=max_attempts,
        )
    if verdict != "SURVIVED" and not (verdict in ("", "KILLED") and eff_survived):
        return AblationHardeningContext.from_report(
            report,
            AblationGapClass.ERROR,
            attempt=attempt,
            max_attempts=max_attempts,
        )

    combined_witnesses: list[DifferentialWitness] = []
    seen_w: set[tuple[str, str, str, str, int | None]] = set()

    def _add_witnesses(items: Sequence[DifferentialWitness]) -> None:
        for w in items:
            if _is_volatile_witness(w):
                continue
            k = (w.kind, w.target_name.lower(), w.expected_value.lower(), w.attribute_name.lower(), w.step_index)
            if k not in seen_w:
                seen_w.add(k)
                combined_witnesses.append(w)

    if eff_survived and compact_trace is not None:
        _add_witnesses(synthesize_step_diff_witnesses(eff_survived, compact_trace))

    ablated_obs = report.get("ablated_observation")
    has_diff_obs = isinstance(ablated_obs, Mapping) and bool(ablated_obs) and bool(normal_observation or final_snapshot)
    diff_had_delta = False
    if has_diff_obs:
        normal_obs = normal_observation or {"aria_snapshot": str(final_snapshot or "")}
        diff = DifferentialAblationOracle(normal_obs, ablated_obs)
        diff_had_delta = diff.has_causal_delta()
        if diff_had_delta:
            _add_witnesses(diff.extract_witnesses())

    if combined_witnesses:
        return AblationHardeningContext.from_report(
            report,
            AblationGapClass.ASSERTION_GAP,
            attempt=attempt,
            max_attempts=max_attempts,
            differential_witnesses=[w.to_dict() for w in combined_witnesses],
        )

    if has_diff_obs and not diff_had_delta:
        return AblationHardeningContext.from_report(
            report,
            AblationGapClass.INPUT_GAP,
            attempt=attempt,
            max_attempts=max_attempts,
        )

    oracle = SnapshotDeltaOracle(initial_snapshot, final_snapshot)
    if not oracle.has_observable_state_delta():
        # No state infection occurred -> genuine INPUT_GAP, must fail closed.
        return AblationHardeningContext.from_report(
            report,
            AblationGapClass.INPUT_GAP,
            attempt=attempt,
            max_attempts=max_attempts,
        )

    disappeared = oracle.disappeared_row_texts()
    appeared = oracle.newly_appeared_texts()
    if not disappeared and not appeared:
        return AblationHardeningContext.from_report(
            report,
            AblationGapClass.INPUT_GAP,
            attempt=attempt,
            max_attempts=max_attempts,
        )

    return AblationHardeningContext.from_report(
        report,
        AblationGapClass.ASSERTION_GAP,
        disappeared_row_texts=disappeared,
        appeared_texts=appeared,
        attempt=attempt,
        max_attempts=max_attempts,
    )