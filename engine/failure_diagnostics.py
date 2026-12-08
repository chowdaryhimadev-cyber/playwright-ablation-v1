"""Read owned execution evidence without repeating mutations or retaining raw logs."""
import hashlib
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from engine.execution_evidence import AssertionEvidence, ExecutionEvidence, read_execution_results
from engine.run_workspace import RunWorkspace
from engine.repair_candidates import CandidateInventory
from engine.query_evidence import QueryBinding, ActionStepBinding
from schemas import TestExecutionResultsModel


class FailureAttempt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    test_id: str
    retry: int = Field(ge=0, strict=True)
    status: Literal['passed', 'failed', 'timedOut', 'skipped', 'interrupted']
    line: int = Field(gt=0, strict=True)
    failed_assertions: list[AssertionEvidence]


class FailureDiagnostic(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1] = 1
    run_id: str
    suite: Literal['core', 'journey', 'adversarial', 'visual']
    check_id: str
    status: Literal['ATTESTED_CHECK_FAILURE', 'NO_ATTESTED_FAILURE', 'EVIDENCE_UNAVAILABLE'] = 'EVIDENCE_UNAVAILABLE'
    spec_path: str = ''
    spec_sha256: str = ''
    report_path: str = ''
    report_sha256: str = ''
    attempts: list[FailureAttempt] = Field(default_factory=list)
    observation_refs: list[str] = Field(default_factory=list)
    locator_attribution_refs: list[str] = Field(default_factory=list)
    candidate_inventories: list[CandidateInventory] = Field(default_factory=list)
    query_bindings: list[QueryBinding] = Field(default_factory=list)
    action_step_bindings: list[ActionStepBinding] = Field(default_factory=list)
    reason: str = 'Current-run failure evidence unavailable'


def diagnose_failure(owner: RunWorkspace, suite: str, check_id: str, spec: Path | None,
                     recorded: TestExecutionResultsModel | None) -> FailureDiagnostic:
    diagnostic = FailureDiagnostic(run_id=owner.run_id, suite=suite, check_id=check_id)
    if (spec is None or recorded is None or recorded.run_id != owner.run_id
            or recorded.runner_exit_code is None or not recorded.evidence_paths):
        return diagnostic
    try:
        spec = owner.owned(spec)
        report_path = owner.owned(Path(recorded.evidence_paths[0]))
        snapshot = report_path.read_bytes()
        spec_snapshot = spec.read_bytes()
        from engine.failure_observations import read_failure_observations
        try:
            observations = read_failure_observations(owner, spec, report_path, recorded.runner_exit_code)
            diagnostic.observation_refs = [str(report_path) + '#' + item.test_id + ':' + str(item.retry)
                                           + ':' + item.snapshot_hash for item in observations]
        except (OSError, ValueError, RuntimeError):
            observations = []
        if observations:
            from engine.query_evidence import read_action_step_bindings
            try:
                diagnostic.action_step_bindings = read_action_step_bindings(
                    owner, spec, report_path, recorded.runner_exit_code)
            except (OSError, ValueError, RuntimeError):
                diagnostic.action_step_bindings = []
            from engine.locator_attribution import read_attributed_locators
            try:
                attributed = read_attributed_locators(owner, spec, report_path, recorded.runner_exit_code)
                diagnostic.locator_attribution_refs = [str(report_path) + '#' + item.test_id + ':'
                    + str(item.retry) + ':' + item.target_hash + ':' + str(item.start) for item in attributed]
            except (OSError, ValueError, RuntimeError):
                # A valid observation does not imply that a locator can be attributed.
                diagnostic.locator_attribution_refs = []
            if diagnostic.locator_attribution_refs:
                from engine.query_evidence import read_query_bindings
                try:
                    diagnostic.query_bindings = read_query_bindings(owner, spec, report_path, recorded.runner_exit_code)
                except (OSError, ValueError, RuntimeError):
                    diagnostic.query_bindings = []
                from engine.repair_candidates import read_candidate_inventories
                try:
                    diagnostic.candidate_inventories = read_candidate_inventories(
                        owner, spec, report_path, recorded.runner_exit_code)
                except (OSError, ValueError, RuntimeError):
                    # Inventory availability never changes the original verdict.
                    diagnostic.candidate_inventories = []
        result = read_execution_results(report_path, spec, owner.run_id, recorded.runner_exit_code)
        if report_path.read_bytes() != snapshot or spec.read_bytes() != spec_snapshot:
            return FailureDiagnostic(run_id=owner.run_id, suite=suite, check_id=check_id)
        if result.runner_error:
            if observations:
                diagnostic.spec_path = str(spec)
                diagnostic.spec_sha256 = hashlib.sha256(spec_snapshot).hexdigest()
                diagnostic.report_path = str(report_path)
                diagnostic.report_sha256 = hashlib.sha256(snapshot).hexdigest()
                diagnostic.reason = 'Failed test observation captured; failure attribution remains unresolved'
            return diagnostic
        report = ExecutionEvidence.model_validate_json(snapshot)
        if report_path.read_bytes() != snapshot or spec.read_bytes() != spec_snapshot:
            return diagnostic
        diagnostic.spec_path = str(spec)
        diagnostic.spec_sha256 = hashlib.sha256(spec_snapshot).hexdigest()
        diagnostic.report_path = str(report_path)
        diagnostic.report_sha256 = hashlib.sha256(snapshot).hexdigest()
        for attempt in report.tests:
            if Path(attempt.file).resolve() != spec:
                continue
            failed = [assertion for assertion in attempt.assertions if assertion.failed]
            if failed or attempt.status != 'passed':
                diagnostic.attempts.append(FailureAttempt(test_id=attempt.test_id, retry=attempt.retry,
                                                         status=attempt.status, line=attempt.line,
                                                         failed_assertions=failed))
        diagnostic.status = 'ATTESTED_CHECK_FAILURE' if result.fail_count else 'NO_ATTESTED_FAILURE'
        diagnostic.reason = ('Executed assertion failed; business defect attribution remains unresolved'
                             if result.fail_count else 'No attested assertion failure in this check')
    except (OSError, ValueError, RuntimeError):
        return FailureDiagnostic(run_id=owner.run_id, suite=suite, check_id=check_id)
    return diagnostic


def save_diagnostic(owner: RunWorkspace, diagnostic: FailureDiagnostic) -> Path:
    if diagnostic.run_id != owner.run_id:
        raise ValueError('Foreign failure diagnostic')
    name = hashlib.sha256(diagnostic.check_id.encode('utf-8')).hexdigest()
    target = owner.owned(owner.handoffs / 'diagnostics' / diagnostic.suite / (name + '.json'))
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name('.' + uuid4().hex + '.tmp')
    try:
        temporary.write_bytes(diagnostic.model_dump_json(indent=2).encode('utf-8'))
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
