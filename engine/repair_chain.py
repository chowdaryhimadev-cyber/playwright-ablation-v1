"""Independently verify an observed isolated experiment, never a qualified fix."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from engine.cleanup_evidence import CleanupPlan, read_cleanup_results
from engine.execution_evidence import ExecutionEvidence, read_execution_results
from engine.repair_attempts import RepairAttempt, RepairCompletion, RepairExecutionIntent, digest
from engine.repair_candidates import read_candidate_inventories, observed_name_edit
from engine.run_workspace import REPO_ROOT, RunWorkspace, workspace_scope
from utils.source_integrity import inspect_source_closure


class RepairExperimentProof(BaseModel):
    model_config = ConfigDict(extra='forbid')
    qualification: Literal['EXPERIMENT_ONLY'] = 'EXPERIMENT_ONLY'
    run_id: str
    check_id: str
    attempt_id: str
    terminal_path: str
    terminal_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    report_path: str
    report_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    tests_executed: int = Field(gt=0, strict=True)
    assertions_executed: int = Field(gt=0, strict=True)


def read_repair_experiment(parent: RunWorkspace, terminal_path: Path) -> RepairExperimentProof:
    terminal_path = parent.owned(terminal_path)
    directory = terminal_path.parent
    if (terminal_path.name != 'terminal.json' or directory.parent != parent.root / 'repair-attempts'
            or not re.fullmatch(r'[a-f0-9]{32}', directory.name)):
        raise ValueError('Repair terminal path does not identify one owned attempt')
    snapshots: dict[Path, bytes] = {}

    def capture(path: Path) -> bytes:
        path = path.resolve()
        data = path.read_bytes()
        if path in snapshots and snapshots[path] != data:
            raise ValueError('Repair chain changed during read')
        snapshots[path] = data
        return data

    capture(parent.owned(parent.root / 'workspace.json'))
    terminal_bytes = capture(terminal_path)
    terminal = RepairAttempt.model_validate_json(terminal_bytes)
    prepared_path = parent.owned(directory / 'prepared.json')
    prepared_bytes = capture(prepared_path)
    prepared = RepairAttempt.model_validate_json(prepared_bytes)
    completion = RepairCompletion.model_validate_json(capture(parent.owned(directory / 'completion.json')))
    if completion.prepared_hash != digest(prepared_bytes) or completion.terminal_hash != digest(terminal_bytes):
        raise ValueError('Repair completion marker does not bind published records')
    terminal_fields = {'stage', 'outcome_reason', 'evidence_paths', 'runner_exit', 'evidence_hashes'}
    if (terminal.run_id != parent.run_id or terminal.attempt_id != directory.name
            or terminal.stage != 'RETEST_PASSED' or terminal.runner_exit != 0
            or terminal.proposal is None or prepared.stage != 'PREPARED'
            or prepared.evidence_paths or prepared.evidence_hashes or prepared.runner_exit is not None
            or terminal.model_dump(exclude=terminal_fields) != prepared.model_dump(exclude=terminal_fields)):
        raise ValueError('Repair attempt identity, stage or observed proposal unavailable')
    child = RunWorkspace(parent.run_id, parent.target_url, directory / 'source')
    metadata = child.owned(child.root / 'workspace.json')
    if not metadata.exists():
        raise ValueError('Candidate workspace identity missing')
    original_spec = parent.owned(Path(terminal.original_spec))
    original_target = parent.owned(Path(terminal.original_target))
    if not original_spec.is_relative_to(parent.output / 'tests') or original_target == original_spec:
        raise ValueError('Original repair inputs outside executable source tree')
    candidate_spec = child.owned(Path(terminal.candidate_spec))
    candidate_target = child.owned(Path(terminal.candidate_target))
    if (candidate_spec != child.root / original_spec.relative_to(parent.root)
            or candidate_target != child.root / original_target.relative_to(parent.root)):
        raise ValueError('Candidate source mapping changed')
    original_closure = inspect_source_closure(original_spec)
    if original_closure != terminal.original_sources or str(original_target) not in original_closure:
        raise ValueError('Original source closure changed')
    expected_copies = {}
    external = {}
    for raw_path, expected_hash in original_closure.items():
        path = Path(raw_path).resolve()
        if path.is_relative_to(parent.root):
            parent.owned(path)
            copied = child.owned(child.root / path.relative_to(parent.root))
            expected_copies[str(copied)] = (terminal.proposal.candidate_hash
                                           if path == original_target else expected_hash)
        elif path in {REPO_ROOT / 'package.json', REPO_ROOT / 'package-lock.json'}:
            external[str(path)] = expected_hash
        else:
            raise ValueError('Original source cannot escape owned snapshot')
        if digest(capture(path)) != expected_hash:
            raise ValueError('Original source bytes changed')
    if terminal.candidate_sources != expected_copies:
        raise ValueError('Candidate snapshot added, dropped or changed source copies')
    for raw_path, expected_hash in expected_copies.items():
        if digest(capture(child.owned(Path(raw_path)))) != expected_hash:
            raise ValueError('Candidate source bytes changed')
    if inspect_source_closure(candidate_spec) != {**expected_copies, **external}:
        raise ValueError('Candidate runtime source closure changed')
    proposal = terminal.proposal
    attribution = proposal.inventory.attribution
    original_report = parent.owned(Path(attribution.report_path))
    if (attribution.target_file != str(original_target)
            or digest(capture(original_report)) != attribution.report_hash
            or proposal.inventory not in read_candidate_inventories(parent, original_spec, original_report, 1)
            or observed_name_edit(proposal.inventory, proposal.selected) != capture(candidate_target)):
        raise ValueError('Original failure or observed proposal lineage changed')
    intent_path = parent.owned(directory / 'execution-intent.json')
    intent = RepairExecutionIntent.model_validate_json(capture(intent_path))
    if intent.prepared_hash != digest(prepared_bytes) or intent.cleanup_plan.run_id != parent.run_id:
        raise ValueError('Pre-execution intent changed')
    auxiliary = {}
    if intent.use_auth:
        from utils.naming import get_auth_state_path
        with workspace_scope(parent):
            original_auth = parent.owned(get_auth_state_path(parent.target_url))
        with workspace_scope(child):
            candidate_auth = child.owned(get_auth_state_path(child.target_url))
        auth_bytes = capture(original_auth)
        if capture(candidate_auth) != auth_bytes:
            raise ValueError('Candidate authentication copy changed')
        auxiliary = {str(original_auth): digest(auth_bytes), str(candidate_auth): digest(auth_bytes)}
    if terminal.auxiliary_sources != auxiliary:
        raise ValueError('Authentication mode or frozen input changed')
    if len(terminal.evidence_paths) != 1:
        raise ValueError('Repair report attribution ambiguous')
    report_path = child.owned(Path(terminal.evidence_paths[0]))
    if (report_path.name != 'execution.json' or report_path.parent.parent != child.root / 'repair'
            or not re.fullmatch(r'[a-f0-9]{32}', report_path.parent.name)):
        raise ValueError('Repair report has no exact execution identity')
    report = ExecutionEvidence.model_validate_json(capture(report_path))
    if (report.execution_id != report_path.parent.name
            or {str(Path(item.file).resolve()) for item in report.planned} != {str(candidate_spec)}
            or {str(Path(item.file).resolve()) for item in report.tests} != {str(candidate_spec)}):
        raise ValueError('Repair execution includes foreign or missing tests')
    plan_path = child.owned(report_path.parent / 'cleanup-plan.json')
    plan = CleanupPlan.model_validate_json(capture(plan_path))
    if (plan != intent.cleanup_plan
            or any(item.spec_file != str(candidate_spec) for item in plan.checks)):
        raise ValueError('Repair cleanup obligations changed after intent')
    source_plan = child.owned(report_path.parent / 'source-plan.json')
    import json
    if json.loads(capture(source_plan)) != {'run_id': parent.run_id,
            'source_closures': {str(candidate_spec): {'files': {**expected_copies, **external}}}}:
        raise ValueError('Repair execution source plan changed')
    journals = sorted((child.root / 'cleanup' / parent.run_id).glob('*.json'))
    required = [intent_path, metadata, report_path, plan_path, source_plan, *journals]
    frozen = {str(path.resolve()): digest(capture(child.owned(path) if path != intent_path else path))
              for path in required}
    if terminal.evidence_hashes != frozen:
        raise ValueError('Repair execution artifacts changed or lack frozen hashes')
    result = read_execution_results(report_path, candidate_spec, parent.run_id, terminal.runner_exit)
    if not result.passed or result.runner_error or result.assertions_executed < 1:
        raise ValueError('Repair report does not prove meaningful isolated PASS')
    if plan.checks:
        checks = read_cleanup_results(plan, report_path, child.root)
        if len(checks) != len(plan.checks) or any(item.outcome.value != 'PASSED' for item in checks):
            raise ValueError('Repair cleanup lacks attributable PASS')
    if (any(path.read_bytes() != data for path, data in snapshots.items())
            or sorted((child.root / 'cleanup' / parent.run_id).glob('*.json')) != journals):
        raise ValueError('Repair evidence changed during complete read')
    return RepairExperimentProof(run_id=parent.run_id, check_id=terminal.check_id,
        attempt_id=terminal.attempt_id, terminal_path=str(terminal_path), terminal_hash=digest(terminal_bytes),
        report_path=str(report_path), report_hash=digest(snapshots[report_path]),
        tests_executed=result.test_count, assertions_executed=result.assertions_executed)
