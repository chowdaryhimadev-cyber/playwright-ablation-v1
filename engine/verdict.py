"""Deterministic, conservative aggregation of current-run execution evidence."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TerminalOutcome(str, Enum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    UNVERIFIED = "UNVERIFIED"
    SKIPPED = "SKIPPED"
    ERROR = "ERROR"


Suite = Literal["core", "journey", "adversarial", "visual", "cleanup"]
ALL_SUITES = ("core", "journey", "adversarial", "visual", "cleanup")


class CheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suite: Suite
    check_id: str = Field(min_length=1)
    outcome: TerminalOutcome
    evidence_paths: list[str] = Field(default_factory=list)
    tests_executed: int = Field(default=0, ge=0, strict=True)
    assertions_executed: int = Field(default=0, ge=0, strict=True)
    error_log: str = ""


class RunVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    exit_code: Literal[0, 1, 2]
    outcomes_by_suite: dict[str, list[CheckResult]]
    counts: dict[str, int]
    failed_at: str | None = None
    error_log: str = ""


def aggregate_verdict(
    run_id: str,
    required: dict[str, list[str]],
    records: list[CheckResult],
    evidence_root: Path,
) -> RunVerdict:
    """Never infer success from lifecycle labels, counts alone, or absent records.

    The caller must inventory checks before execution. Existing files are necessary
    evidence links, not a claim that artifact contents prove business correctness.
    """
    indexed: dict[tuple[str, str], list[CheckResult]] = {}
    for record in records:
        indexed.setdefault((record.suite, record.check_id), []).append(record)
    grouped: dict[str, list[CheckResult]] = {}
    root = evidence_root.resolve()
    for suite, check_ids in required.items():
        # An enabled suite with no registered checks is incomplete, not vacuous success.
        grouped[suite] = []
        for check_id in dict.fromkeys(check_ids or ["__missing_suite__"]):
            candidates = indexed.get((suite, check_id), [])
            if len(candidates) != 1:
                record = CheckResult(suite=suite, check_id=check_id,
                                     outcome=TerminalOutcome.ERROR,
                                     error_log="Missing or duplicate required check result")
            else:
                record = candidates[0].model_copy(deep=True)
                if record.outcome in (TerminalOutcome.PASSED, TerminalOutcome.FAILED):
                    try:
                        linked = bool(record.evidence_paths) and all(
                            Path(p).resolve().is_relative_to(root)
                            and Path(p).is_file() and Path(p).stat().st_size > 0
                            for p in record.evidence_paths
                        )
                    except OSError:
                        linked = False
                    if not linked:
                        record.outcome = TerminalOutcome.UNVERIFIED
                        record.error_log = "Missing, empty, unreadable, or out-of-run evidence"
                    elif record.tests_executed == 0:
                        record.outcome = TerminalOutcome.SKIPPED
                        record.error_log = "No checks executed"
                    elif record.assertions_executed == 0:
                        record.outcome = TerminalOutcome.UNVERIFIED
                        record.error_log = "No recorded behavioral assertions executed"
            grouped[suite].append(record)
    if not grouped:
        grouped["core"] = [CheckResult(suite="core", check_id="__missing_suite__",
                                       outcome=TerminalOutcome.ERROR,
                                       error_log="No required checks registered")]
    # Unregistered results must not hide missing inventory or extra failures.
    for (suite, check_id), candidates in indexed.items():
        if suite not in required or check_id not in required[suite]:
            grouped.setdefault(suite, []).append(CheckResult(
                suite=suite, check_id=check_id, outcome=TerminalOutcome.ERROR,
                error_log="Result is absent from the required-check inventory"))
    counts = {outcome.value: 0 for outcome in TerminalOutcome}
    details = []
    for results in grouped.values():
        for record in results:
            counts[record.outcome.value] += 1
            if record.error_log:
                details.append(f"{record.suite}/{record.check_id}: {record.error_log}")
    incomplete = any(counts[o.value] for o in TerminalOutcome
                     if o not in (TerminalOutcome.PASSED, TerminalOutcome.FAILED))
    code = 2 if incomplete else (1 if counts["FAILED"] else 0)
    return RunVerdict(run_id=run_id, exit_code=code, outcomes_by_suite=grouped,
                      counts=counts,
                      failed_at=datetime.now(timezone.utc).isoformat() if code else None,
                      error_log="\n".join(details))
