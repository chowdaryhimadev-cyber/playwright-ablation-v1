"""Single-source-of-truth execution contract shared across Planner, TAO Runner, Compiler, and Auditor."""

from __future__ import annotations

import re
from typing import Any, ClassVar, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

PostconditionKind = Literal[
    "url_matches",
    "text_visible",
    "element_state",
    "network_status",
    "entity_persisted",
    "error_displayed",
    "dialog_handled",
]

SubGoalKind = Literal[
    "auth",
    "navigate",
    "act",
    "assert",
    "reload_verify",
]

SubGoalStatus = Literal[
    "pending",
    "in_progress",
    "passed",
    "failed",
    "stalled",
]

_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{ENV:[A-Za-z_][A-Za-z0-9_]*\}$")
_SECRET_KEY_RE = re.compile(
    r"(?:^|[_.\-])(?:password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|client_?secret|credential)s?(?:$|[_.\-])",
    re.IGNORECASE,
)
_SUBGOAL_ID_RE = re.compile(r"^([A-Za-z]+)-(\d+)$")
_POSTCONDITION_ID_RE = re.compile(r"^[A-Za-z]+-\d+$")


class Postcondition(BaseModel):
    """Atomic verifiable postcondition attached to a SubGoal."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    kind: PostconditionKind
    description: str = Field(min_length=1)
    expected_signals: list[str] = Field(default_factory=list)
    required: bool = True
    immutable: bool = True
    verified_evidence: dict[str, Any] | None = None


class SubGoal(BaseModel):
    """Bounded unit of execution with explicit inputs, budget, and postconditions."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    order: int = Field(ge=1)
    kind: SubGoalKind
    intent: str = Field(min_length=1)
    inputs: dict[str, str] = Field(default_factory=dict)
    postconditions: list[Postcondition] = Field(default_factory=list)
    max_actions: int = Field(default=5, ge=1, le=50)
    status: SubGoalStatus = "pending"


class TestContract(BaseModel):
    """Unified test specification eliminating multi-stage re-interpretation of raw English goals."""

    __test__: ClassVar[bool] = False
    model_config = ConfigDict(extra="forbid")

    contract_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    start_url: str = Field(min_length=1)
    raw_goal: str = Field(min_length=1)
    auth_profile: str | None = None
    reset_state_cmd: str | None = None
    subgoals: list[SubGoal] = Field(default_factory=list)

    def to_yaml_dict(self) -> dict[str, Any]:
        """Serialize contract to a plain JSON/YAML-compatible dictionary."""
        return self.model_dump(mode="json")

    def to_yaml_str(self) -> str:
        """Serialize contract to a human-editable YAML document."""
        return yaml.safe_dump(self.to_yaml_dict(), sort_keys=False, allow_unicode=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, validate: bool = True) -> "TestContract":
        """Rehydrate a TestContract from a dictionary and optionally enforce contract invariants."""
        contract = cls.model_validate(data)
        if validate:
            contract.validate_contract()
        return contract

    @classmethod
    def from_yaml_str(cls, raw_yaml: str, *, validate: bool = True) -> "TestContract":
        """Rehydrate a TestContract from a YAML string."""
        loaded = yaml.safe_load(raw_yaml)
        if not isinstance(loaded, dict):
            raise ValueError("YAML payload must deserialize to a mapping dictionary.")
        return cls.from_dict(loaded, validate=validate)

    def validate_contract(self) -> "TestContract":
        """Enforce structural, sequential, postcondition, and secret-safety invariants."""
        if not self.subgoals:
            raise ValueError("TestContract must define at least one SubGoal.")

        seen_sg_ids: set[str] = set()
        seen_pc_ids: set[str] = set()
        sg_prefix: str | None = None
        required_pc_count = 0

        for expected_idx, sg in enumerate(self.subgoals, start=1):
            if sg.id in seen_sg_ids:
                raise ValueError(f"Duplicate SubGoal id '{sg.id}'.")
            seen_sg_ids.add(sg.id)

            if sg.order != expected_idx:
                raise ValueError(
                    f"SubGoal '{sg.id}' has non-sequential order {sg.order}; expected {expected_idx}."
                )

            m = _SUBGOAL_ID_RE.match(sg.id)
            if not m:
                raise ValueError(
                    f"SubGoal id '{sg.id}' must follow '<PREFIX>-<N>' format (e.g. 'SG-{expected_idx}')."
                )
            prefix, num_str = m.group(1), m.group(2)
            if sg_prefix is None:
                sg_prefix = prefix
            elif prefix != sg_prefix:
                raise ValueError(
                    f"Inconsistent SubGoal id prefix '{prefix}' on '{sg.id}'; expected '{sg_prefix}'."
                )
            if int(num_str) != expected_idx:
                raise ValueError(
                    f"Non-sequential SubGoal id '{sg.id}'; expected '{sg_prefix}-{expected_idx}'."
                )

            for key, val in sg.inputs.items():
                if _SECRET_KEY_RE.search(key):
                    if not isinstance(val, str) or not _ENV_PLACEHOLDER_RE.match(val.strip()):
                        raise ValueError(
                            f"Plaintext or unwrapped secret rejected for input '{key}' in SubGoal '{sg.id}'; "
                            "must use '${ENV:VAR_NAME}'."
                        )

            for pc in sg.postconditions:
                if pc.id in seen_pc_ids:
                    raise ValueError(f"Duplicate Postcondition id '{pc.id}'.")
                if not _POSTCONDITION_ID_RE.match(pc.id):
                    raise ValueError(
                        f"Postcondition id '{pc.id}' must follow '<PREFIX>-<N>' format (e.g. 'PC-1')."
                    )
                seen_pc_ids.add(pc.id)
                if pc.required:
                    required_pc_count += 1

        if required_pc_count < 1:
            raise ValueError("TestContract must contain at least one required Postcondition.")

        return self

    def enforce_immutable_postconditions(self, candidate: "TestContract") -> None:
        """Mechanical lock ensuring repair/healer passes never drop or weaken immutable postconditions."""
        cand_pcs: dict[str, Postcondition] = {
            pc.id: pc for sg in candidate.subgoals for pc in sg.postconditions
        }
        for sg in self.subgoals:
            for pc in sg.postconditions:
                if not pc.immutable:
                    continue
                if pc.id not in cand_pcs:
                    raise ValueError(f"Immutable Postcondition '{pc.id}' was dropped.")
                after_pc = cand_pcs[pc.id]
                if not after_pc.immutable:
                    raise ValueError(f"Immutable flag on Postcondition '{pc.id}' cannot be disabled.")
                if pc.required and not after_pc.required:
                    raise ValueError(f"Immutable Postcondition '{pc.id}' cannot be weakened to optional.")
                if (
                    after_pc.kind != pc.kind
                    or after_pc.description != pc.description
                    or after_pc.expected_signals != pc.expected_signals
                ):
                    raise ValueError(
                        f"Immutable Postcondition '{pc.id}' definition (kind/description/expected_signals) was altered."
                    )
