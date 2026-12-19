"""Deterministic Snapshot Delta Oracle & RIPR Ablation Hardener.

Prevents non-discriminating static assertions before Playwright execution
and classifies surviving ablation mutants into INPUT_GAP vs ASSERTION_GAP.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from utils.pipeline_contracts import AblationGapClass, AblationHardeningContext, DifferentialWitness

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
            if not label or len(label) < 4:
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
            if not label or len(label) < 3:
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
            k = (w.kind, w.target_name.lower(), w.expected_value.lower())
            if k in seen:
                continue
            seen.add(k)
            uniq.append(w)
            if len(uniq) >= limit:
                break
        return uniq


def classify_ablation_survivor(
    report: Mapping[str, Any],
    *,
    initial_snapshot: str | None,
    final_snapshot: str | None,
    attempt: int = 1,
    normal_observation: Mapping[str, Any] | None = None,
) -> AblationHardeningContext:
    """RIPR disambiguation for a SURVIVED ablation report."""
    verdict = str(report.get("verdict") or "").strip().upper()
    if verdict == "KILLED":
        return AblationHardeningContext.from_report(report, AblationGapClass.KILLED, attempt=attempt)
    if verdict != "SURVIVED":
        return AblationHardeningContext.from_report(report, AblationGapClass.ERROR, attempt=attempt)

    ablated_obs = report.get("ablated_observation")
    if isinstance(ablated_obs, Mapping) and ablated_obs and (normal_observation or final_snapshot):
        normal_obs = normal_observation or {"aria_snapshot": str(final_snapshot or "")}
        diff = DifferentialAblationOracle(normal_obs, ablated_obs)
        if not diff.has_causal_delta():
            return AblationHardeningContext.from_report(report, AblationGapClass.INPUT_GAP, attempt=attempt)
        return AblationHardeningContext.from_report(
            report,
            AblationGapClass.ASSERTION_GAP,
            attempt=attempt,
            differential_witnesses=[w.to_dict() for w in diff.extract_witnesses()],
        )

    oracle = SnapshotDeltaOracle(initial_snapshot, final_snapshot)
    if not oracle.has_observable_state_delta():
        # No state infection occurred -> genuine INPUT_GAP, must fail closed.
        return AblationHardeningContext.from_report(report, AblationGapClass.INPUT_GAP, attempt=attempt)

    return AblationHardeningContext.from_report(
        report,
        AblationGapClass.ASSERTION_GAP,
        disappeared_row_texts=oracle.disappeared_row_texts(),
        appeared_texts=oracle.newly_appeared_texts(),
        attempt=attempt,
    )