"""Enterprise pipeline contracts for stage-routed failure propagation and
ablation-guided assertion hardening (AutoCodeRover + StrykerJS + Meta ACH).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence


class PipelineStage(str, Enum):
    EXPLORER = "explorer"
    TRACE_SYNTHESIS = "trace_synthesis"
    IR_COMPILE = "ir_compile"
    AST_VALIDATE = "ast_validate"
    RUNTIME_EXEC = "runtime_exec"
    ABLATION = "ablation"


class AblationGapClass(str, Enum):
    """RIPR classification for Action Ablation verdicts."""
    KILLED = "killed"
    INPUT_GAP = "input_gap"          # Action produced no observable DOM/value delta -> fail closed
    ASSERTION_GAP = "assertion_gap"  # DOM/value diverged, but emitted oracle was static/weak -> 1-shot harden
    ERROR = "error"


@dataclass(frozen=True)
class StageFailure:
    """Typed failure record preventing silent fallback masking across stages."""
    stage: PipelineStage
    code: str
    message: str
    recoverable: bool = False
    evidence: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "code": self.code,
            "message": self.message,
            "recoverable": self.recoverable,
            "evidence": dict(self.evidence),
        }

    def format_diagnostic(self) -> str:
        return f"[{self.stage.value.upper()}:{self.code}] {self.message}"


@dataclass(frozen=True)
class DifferentialWitness:
    """A pinning oracle candidate: a state where normal run != ablated run."""
    kind: str
    target_role: str = ""
    target_name: str = ""
    target_property: str = ""
    expected_value: str = ""
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target_role": self.target_role,
            "target_name": self.target_name,
            "target_property": self.target_property,
            "expected_value": self.expected_value,
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "DifferentialWitness":
        return cls(
            kind=str(d.get("kind") or ""),
            target_role=str(d.get("target_role") or ""),
            target_name=str(d.get("target_name") or ""),
            target_property=str(d.get("target_property") or ""),
            expected_value=str(d.get("expected_value") or ""),
            rationale=str(d.get("rationale") or ""),
        )


@dataclass(frozen=True)
class AblationHardeningContext:
    """Bounded 1-shot feedback contract routed from Orchestrator_v5 -> IRCompiler."""
    gap_class: AblationGapClass
    neutralized_actions: tuple[str, ...] = ()
    surviving_expect_lines: tuple[str, ...] = ()
    excluded_properties: tuple[str, ...] = ()
    disappeared_row_texts: tuple[str, ...] = ()
    appeared_texts: tuple[str, ...] = ()
    attempt: int = 1
    differential_witnesses: tuple[dict[str, Any], ...] = ()

    @property
    def can_harden(self) -> bool:
        return self.gap_class == AblationGapClass.ASSERTION_GAP and self.attempt <= 1

    def is_property_excluded(self, prop_name: str | None) -> bool:
        if not prop_name:
            return False
        low = prop_name.strip().lower()
        if any(low == p.lower() for p in self.excluded_properties):
            return True
        return any(f".{prop_name}" in line for line in self.surviving_expect_lines)

    @classmethod
    def from_report(
        cls,
        report: Mapping[str, Any],
        gap_class: AblationGapClass,
        *,
        disappeared_row_texts: Sequence[str] = (),
        appeared_texts: Sequence[str] = (),
        attempt: int = 1,
        differential_witnesses: Sequence[Mapping[str, Any]] = (),
    ) -> "AblationHardeningContext":
        return cls(
            gap_class=gap_class,
            neutralized_actions=tuple(str(x) for x in (report.get("neutralized_actions") or [])),
            surviving_expect_lines=tuple(str(x) for x in (report.get("expect_lines") or [])),
            disappeared_row_texts=tuple(disappeared_row_texts),
            appeared_texts=tuple(appeared_texts),
            attempt=attempt,
            differential_witnesses=tuple(dict(w) for w in differential_witnesses),
        )