"""Evaluate actual resource lifecycle probes against frozen cleanup contracts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from engine.execution_evidence import ExecutionEvidence
from engine.verdict import CheckResult, TerminalOutcome
from schemas import ApiFixtureModel
from utils.fixture_lifecycle_codegen import SOURCE


class StrictRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CleanupCheck(StrictRecord):
    check_id: str
    fixture_id: str
    spec_file: str
    spec_hash: str
    source_hash: str
    absence_statuses: list[Literal[404, 410]] = Field(min_length=1)
    verification_declared: bool = Field(strict=True)


class CleanupPlan(StrictRecord):
    version: Literal[1] = 1
    run_id: str
    checks: list[CleanupCheck]


class Probe(StrictRecord):
    stage: Literal["creation", "presence", "deletion", "absence"]
    status: int = Field(ge=100, le=599, strict=True)
    identity_hash: str | None


class ResourceJournal(StrictRecord):
    version: Literal[2]
    revision: int = Field(ge=0, le=5, strict=True)
    run_id: str
    check_id: str
    fixture_id: str
    test_id: str
    spec_file: str
    retry: int = Field(ge=0, le=2, strict=True)
    resource_token: str
    source_file: str
    source_hash: str
    state: Literal["INTENT", "CREATED", "COMPLETE", "ERROR"]
    error_kind: str | None
    probes: list[Probe]


def validate_resource_history(history: list[tuple[Path, ResourceJournal]]) -> ResourceJournal:
    """Reject missing or rewritten checkpoints before trusting a terminal record."""
    if not history:
        raise ValueError("Missing resource history")
    ordered = sorted(history, key=lambda item: item[1].revision)
    initial = ordered[0][1]
    if str(UUID(initial.resource_token)) != initial.resource_token:
        raise ValueError("Invalid resource token")
    identity = initial.model_dump(exclude={"revision", "state", "error_kind", "probes"})
    previous = None
    stages = ["creation", "presence", "deletion", "absence"]
    for revision, (path, journal) in enumerate(ordered):
        if (journal.revision != revision
                or path.name != f"{journal.resource_token}.{revision:06d}.json"
                or journal.model_dump(exclude={"revision", "state", "error_kind", "probes"}) != identity):
            raise ValueError("Resource history sequence or identity changed")
        observed_stages = [probe.stage for probe in journal.probes]
        if (len(set(observed_stages)) != len(observed_stages)
                or observed_stages != [stage for stage in stages if stage in observed_stages]):
            raise ValueError("Resource probe order changed")
        if previous is None:
            if journal.state != "INTENT" or journal.probes or journal.error_kind is not None:
                raise ValueError("Resource history must begin before mutation")
        else:
            if previous.state in {"COMPLETE", "ERROR"}:
                raise ValueError("Resource history continued after a terminal checkpoint")
            old = previous.probes
            if journal.probes[:len(old)] != old or len(journal.probes) not in {len(old), len(old) + 1}:
                raise ValueError("Resource history rewrote or dropped probes")
            if journal.state == "ERROR":
                if not journal.error_kind:
                    raise ValueError("Resource error checkpoint has no reason")
            elif journal.error_kind is not None:
                raise ValueError("Non-error checkpoint carries an error")
            elif previous.state == "INTENT":
                if journal.state != "CREATED" or observed_stages != ["creation"]:
                    raise ValueError("Creation checkpoint is missing")
            elif journal.state == "CREATED":
                if len(journal.probes) != len(old) + 1:
                    raise ValueError("Probe checkpoint did not append evidence")
            elif journal.state == "COMPLETE":
                if journal.probes != old:
                    raise ValueError("Completion checkpoint changed probes")
            else:
                raise ValueError("Resource state moved backwards")
        previous = journal
    return ordered[-1][1]


def build_cleanup_plan(run_id: str, suite: str, specs: dict[str, Path],
                       fixtures: dict[str, list[ApiFixtureModel]]) -> CleanupPlan:
    reviewed_hash = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    checks = []
    for check_id, definitions in fixtures.items():
        if check_id not in specs:
            continue
        seen = set()
        for fixture in definitions:
            if fixture.fixture_id in seen:
                raise ValueError("Duplicate fixture cleanup obligation")
            seen.add(fixture.fixture_id)
            checks.append(CleanupCheck(
                check_id=json.dumps([suite, check_id, fixture.fixture_id], separators=(",", ":")),
                fixture_id=fixture.fixture_id, spec_file=str(specs[check_id].resolve()),
                spec_hash=hashlib.sha256(specs[check_id].read_bytes()).hexdigest(),
                source_hash=reviewed_hash, absence_statuses=fixture.absence_statuses,
                verification_declared=fixture.verification_endpoint is not None,
            ))
    return CleanupPlan(run_id=run_id, checks=checks)


def read_cleanup_results(plan: CleanupPlan, report_path: Path, run_root: Path) -> list[CheckResult]:
    results = []
    evidence_root = run_root.resolve()
    journals = []
    history_paths: dict[str, list[Path]] = {}
    report = None
    integrity_error = False
    paths = sorted((evidence_root / "cleanup" / plan.run_id).glob("*.json"))
    try:
        if not report_path.resolve().is_relative_to(evidence_root):
            raise ValueError("Foreign cleanup report")
        report = ExecutionEvidence.model_validate_json(report_path.read_bytes())
        if report.run_id != plan.run_id:
            raise ValueError("Stale execution report")
        histories: dict[str, list[tuple[Path, ResourceJournal]]] = {}
        for journal_path in paths:
            if not journal_path.resolve().is_relative_to(evidence_root):
                raise ValueError("Foreign journal path")
            journal = ResourceJournal.model_validate_json(journal_path.read_bytes())
            if journal.run_id != plan.run_id:
                raise ValueError("Stale resource journal")
            histories.setdefault(journal.resource_token, []).append((journal_path, journal))
        for token, history in histories.items():
            terminal = validate_resource_history(history)
            history_paths[token] = [path for path, _ in history]
            journals.append((max(history, key=lambda item: item[1].revision)[0], terminal))
    except (OSError, ValueError):
        integrity_error = True
    # Shared run ledger can contain other suites, but only declared checks may pass.
    for check in plan.checks:
        matches = [(path, journal) for path, journal in journals if journal.check_id == check.check_id]
        outcome = TerminalOutcome.UNVERIFIED
        error = "Cleanup has no attributable resource verification"
        tests = assertions = 0
        linked = [str(report_path.resolve())] + [str(path) for _, journal in matches
                                                for path in history_paths[journal.resource_token]]
        try:
            if integrity_error or report is None:
                raise ValueError("Invalid cleanup execution evidence")
            spec = Path(check.spec_file).resolve()
            manifest = report.manifests.get(check.spec_file, {})
            if (not spec.is_relative_to(evidence_root)
                    or hashlib.sha256(spec.read_bytes()).hexdigest() != check.spec_hash
                    or manifest.get("source_hash") != check.spec_hash):
                raise ValueError("Cleanup spec does not match frozen source")
            planned_entries = [t for t in report.planned if str(Path(t.file).resolve()) == check.spec_file]
            attempt_entries = [t for t in report.tests if str(Path(t.file).resolve()) == check.spec_file]
            planned = {t.test_id for t in planned_entries}
            attempts = {(t.test_id, t.retry) for t in attempt_entries}
            if (len(planned) != len(planned_entries) or len(attempts) != len(attempt_entries)
                    or any(not t.source_unchanged for t in attempt_entries)):
                raise ValueError("Duplicate or source-modified cleanup test attribution")
            covered = set()
            tokens = set()
            failed = incomplete = False
            if not check.verification_declared:
                incomplete = True
            for _, journal in matches:
                if (journal.fixture_id != check.fixture_id or journal.spec_file != check.spec_file
                        or journal.test_id not in planned or (journal.test_id, journal.retry) not in attempts
                        or journal.resource_token in tokens):
                    raise ValueError("Unregistered or duplicate cleanup evidence")
                tokens.add(journal.resource_token)
                covered.add((journal.test_id, journal.retry))
                source = Path(journal.source_file).resolve()
                if (not source.is_relative_to(evidence_root) or journal.source_hash != check.source_hash
                        or hashlib.sha256(source.read_bytes()).hexdigest() != check.source_hash):
                    raise ValueError("Cleanup helper does not match reviewed source")
                stages = [p.stage for p in journal.probes]
                if stages != ["creation", "presence", "deletion", "absence"] or journal.state != "COMPLETE":
                    incomplete = True
                    continue
                creation, presence, deletion, absence = journal.probes
                if (not 200 <= creation.status < 300 or not creation.identity_hash
                        or not 200 <= presence.status < 300 or presence.identity_hash != creation.identity_hash):
                    incomplete = True
                    continue
                tests += 1  # One actual created-resource lifecycle with an attributable presence probe.
                assertions += 3  # Identity presence, DELETE acceptance, post-delete absence checks.
                if not (200 <= deletion.status < 300 or deletion.status in (404, 410)):
                    failed = True
                if absence.status not in check.absence_statuses:
                    failed = True
            if (not planned or {test_id for test_id, _ in attempts} != planned
                    or covered != attempts or not matches):
                incomplete = True
            if incomplete:
                outcome, error = TerminalOutcome.UNVERIFIED, "One or more cleanup obligations lack complete probes"
            elif failed:
                outcome, error = TerminalOutcome.FAILED, "Resource deletion or absence verification failed"
            else:
                outcome, error = TerminalOutcome.PASSED, ""
        except (OSError, ValueError):
            outcome, error = TerminalOutcome.ERROR, "Cleanup attribution or source integrity failed"
        results.append(CheckResult(suite="cleanup", check_id=check.check_id, outcome=outcome,
                                   tests_executed=tests, assertions_executed=assertions,
                                   evidence_paths=linked, error_log=error))
    return results
