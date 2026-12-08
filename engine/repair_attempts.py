"""Retest locator candidates without ever modifying the original source tree."""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from engine.cleanup_evidence import CleanupPlan, build_cleanup_plan

from engine.run_workspace import RunWorkspace, workspace_scope
from engine.repair_candidates import ObservedRepairProposal, ObservedCandidate
from schemas import ApiFixtureModel, TestExecutionResultsModel
from utils.source_integrity import inspect_source_closure


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RepairAttempt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1] = 1
    attempt_id: str
    run_id: str
    check_id: str
    stage: Literal['PREPARED', 'RETEST_PASSED', 'RETEST_FAILED', 'INTERRUPTED', 'ERROR']
    original_spec: str
    original_target: str
    candidate_spec: str
    candidate_target: str
    original_sources: dict[str, str]
    candidate_sources: dict[str, str]
    auxiliary_sources: dict[str, str] = Field(default_factory=dict)
    evidence_paths: list[str] = []
    outcome_reason: str = ''
    proposal: ObservedRepairProposal | None = None
    runner_exit: int | None = Field(default=None, strict=True)
    evidence_hashes: dict[str, str] = Field(default_factory=dict)


class RepairExecutionIntent(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1] = 1
    prepared_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    use_auth: bool = Field(strict=True)
    cleanup_plan: CleanupPlan


class RepairCompletion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1] = 1
    prepared_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    terminal_hash: str = Field(pattern=r'^[a-f0-9]{64}$')


@dataclass(frozen=True)
class PreparedRepair:
    parent: RunWorkspace
    workspace: RunWorkspace
    directory: Path
    record: RepairAttempt

    @property
    def spec(self) -> Path:
        return Path(self.record.candidate_spec)

    def sources_unchanged(self) -> bool:
        try:
            if self.record.proposal is not None:
                attribution = self.record.proposal.inventory.attribution
                report = self.parent.owned(Path(attribution.report_path))
                if digest(report.read_bytes()) != attribution.report_hash:
                    return False
            return all(digest(Path(path).read_bytes()) == expected
                       for path, expected in {**self.record.original_sources,
                                              **self.record.candidate_sources,
                                              **self.record.auxiliary_sources}.items())
        except (OSError, ValueError):
            return False

    def finish(self, stage: str, evidence: list[str], reason: str,
               runner_exit: int | None = None) -> Path:
        if stage == 'PREPARED':
            raise ValueError('Repair terminal stage required')
        if stage == 'RETEST_PASSED' and (not evidence or not self.sources_unchanged()):
            raise ValueError('Passing repair requires unchanged sources and execution evidence')
        for path in evidence:
            self.workspace.owned(Path(path))
        frozen = {}
        intent = self.directory / 'execution-intent.json'
        if stage == 'RETEST_PASSED':
            if runner_exit != 0 or len(evidence) != 1 or not intent.exists():
                raise ValueError('Passing repair requires frozen execution intent and runner evidence')
            report = self.workspace.owned(Path(evidence[0]))
            paths = [intent, self.workspace.root / 'workspace.json', report,
                     report.parent / 'source-plan.json', report.parent / 'cleanup-plan.json',
                     *sorted((self.workspace.root / 'cleanup' / self.parent.run_id).glob('*.json'))]
            frozen = {str(path.resolve()): digest(path.read_bytes()) for path in paths}
        record = self.record.model_copy(update={'stage': stage, 'evidence_paths': evidence,
                                               'outcome_reason': reason, 'runner_exit': runner_exit,
                                               'evidence_hashes': frozen})
        record = RepairAttempt.model_validate(record.model_dump())
        target = self.parent.owned(self.directory / 'terminal.json')
        # Exclusive terminal publication: an interrupted/failed attempt cannot be overwritten.
        with target.open('x', encoding='utf-8') as stream:
            stream.write(record.model_dump_json(indent=2))
        completion = RepairCompletion(prepared_hash=digest((self.directory / 'prepared.json').read_bytes()),
                                      terminal_hash=digest(target.read_bytes()))
        with (self.directory / 'completion.json').open('x', encoding='utf-8') as stream:
            stream.write(completion.model_dump_json(indent=2))
        return target


def prepare_repair(parent: RunWorkspace, check_id: str, spec: Path, target: Path,
                   candidate: bytes, use_auth: bool = False,
                   *, proposal: ObservedRepairProposal | None = None) -> PreparedRepair:
    spec, target = parent.owned(spec), parent.owned(target)
    if not spec.is_relative_to(parent.output / 'tests'):
        raise ValueError('Repair spec must belong to the owned executable test tree')
    original = inspect_source_closure(spec)
    if proposal is not None and (proposal.candidate_hash != digest(candidate)
            or proposal.inventory.attribution.target_file != str(target)
            or proposal.inventory.attribution.target_hash != digest(target.read_bytes())):
        raise ValueError('Observed proposal does not match repair sources')
    if proposal is not None:
        from engine.repair_candidates import read_candidate_inventories, observed_name_edit
        inventories = read_candidate_inventories(parent, spec,
            Path(proposal.inventory.attribution.report_path), 1)
        if (proposal.inventory not in inventories
                or observed_name_edit(proposal.inventory, proposal.selected) != candidate):
            raise ValueError('Observed proposal lacks current original failure evidence')
    if str(target) not in original or target == spec:
        raise ValueError('Repair target must be an imported source dependency, not the spec')
    from utils.repair_integrity import locator_only_repair
    if not locator_only_repair(target.read_bytes().decode('utf-8'), candidate.decode('utf-8')):
        raise ValueError('Candidate changes more than eligible locator arguments')
    attempt_id = uuid4().hex
    directory = parent.owned(parent.root / 'repair-attempts' / attempt_id)
    child = RunWorkspace(parent.run_id, parent.target_url, directory / 'source')
    child.prepare()
    candidate_sources = {}
    repo = Path(__file__).resolve().parents[1]
    for source, expected in original.items():
        path = Path(source).resolve()
        data = path.read_bytes()
        if digest(data) != expected:
            raise ValueError('Repair input changed while snapshotting')
        if not path.is_relative_to(parent.root):
            if path not in {repo / 'package.json', repo / 'package-lock.json'}:
                raise ValueError('Repair source outside the owned run cannot be isolated')
            continue
        copy = child.owned(child.root / path.relative_to(parent.root))
        copy.parent.mkdir(parents=True, exist_ok=True)
        content = candidate if path == target else data
        with copy.open('xb') as stream:
            stream.write(content)
        candidate_sources[str(copy)] = digest(content)
    auxiliary_sources = {}
    if use_auth:
        from utils.naming import get_auth_state_path
        with workspace_scope(parent):
            auth = parent.owned(get_auth_state_path(parent.target_url))
        with workspace_scope(child):
            copied_auth = child.owned(get_auth_state_path(child.target_url))
        copied_auth.parent.mkdir(parents=True, exist_ok=True)
        auth_bytes = auth.read_bytes()
        copied_auth.write_bytes(auth_bytes)
        auxiliary_sources = {str(auth): digest(auth_bytes), str(copied_auth): digest(auth_bytes)}
    record = RepairAttempt(
        attempt_id=attempt_id, run_id=parent.run_id, check_id=check_id, stage='PREPARED',
        original_spec=str(spec), original_target=str(target),
        candidate_spec=str(child.root / spec.relative_to(parent.root)),
        candidate_target=str(child.root / target.relative_to(parent.root)),
        original_sources=original, candidate_sources=candidate_sources, proposal=proposal,
        auxiliary_sources=auxiliary_sources)
    prepared = PreparedRepair(parent, child, directory, record)
    if not prepared.sources_unchanged():
        raise ValueError('Repair snapshot changed before preparation completed')
    with (directory / 'prepared.json').open('x', encoding='utf-8') as stream:
        stream.write(record.model_dump_json(indent=2))
    return prepared


def prepare_observed_repair(parent: RunWorkspace, check_id: str, spec: Path,
                            report: Path, runner_exit: int, selected: ObservedCandidate,
                            use_auth: bool = False) -> PreparedRepair:
    from engine.repair_candidates import read_candidate_inventories, observed_name_edit
    inventories = read_candidate_inventories(parent, spec, report, runner_exit)
    matches = [item for item in inventories if selected in item.candidates]
    if len(matches) != 1:
        raise ValueError('Candidate does not identify one failed action inventory')
    inventory = matches[0]
    candidate = observed_name_edit(inventory, selected)
    proposal = ObservedRepairProposal(inventory=inventory, selected=selected,
                                     candidate_hash=digest(candidate))
    prepared = prepare_repair(parent, check_id, spec, Path(inventory.attribution.target_file),
                              candidate, use_auth, proposal=proposal)
    try:
        if read_candidate_inventories(parent, spec, report, runner_exit) != inventories:
            raise ValueError('Original failure evidence changed during preparation')
    except Exception:
        prepared.finish('ERROR', [], 'Original observed proposal evidence changed')
        raise
    return prepared


async def retest_repair(prepared: PreparedRepair, use_auth: bool,
                        fixtures: list[ApiFixtureModel]) -> tuple[TestExecutionResultsModel, Path]:
    from engine.playwright_runner import execute_suite
    from engine.execution_evidence import read_execution_results
    from engine.cleanup_evidence import build_cleanup_plan, read_cleanup_results
    check = prepared.record.check_id
    try:
        if not prepared.sources_unchanged():
            raise ValueError('Repair inputs changed before retest')
        if bool(prepared.record.auxiliary_sources) != use_auth:
            raise ValueError('Repair authentication mode differs from prepared snapshot')
        intent = RepairExecutionIntent(prepared_hash=digest((prepared.directory / 'prepared.json').read_bytes()),
            use_auth=use_auth, cleanup_plan=build_cleanup_plan(prepared.parent.run_id, 'repair',
                {check: prepared.spec}, {check: fixtures}))
        with (prepared.directory / 'execution-intent.json').open('x', encoding='utf-8') as stream:
            stream.write(intent.model_dump_json(indent=2))
        with workspace_scope(prepared.workspace):
            results = await execute_suite({check: prepared.spec}, 'repair', prepared.workspace.run_id,
                                          prepared.workspace.root, prepared.workspace.target_url,
                                          use_auth, True, timeout=120,
                                          cleanup_fixtures={check: fixtures})
            result = results[check]
            runner_exit = result.runner_exit_code
            report = None
            if result.evidence_paths and result.runner_exit_code is not None:
                report = prepared.workspace.owned(Path(result.evidence_paths[0]))
                result = read_execution_results(report, prepared.spec, prepared.workspace.run_id,
                                                result.runner_exit_code)
            else:
                result.passed = False
                result.runner_error = 'Repair retest has no attributable execution evidence'
            if fixtures:
                plan = build_cleanup_plan(prepared.workspace.run_id, 'repair', {check: prepared.spec},
                                          {check: fixtures})
                checks = read_cleanup_results(plan, report, prepared.workspace.root) if report is not None else []
                if not checks or any(item.outcome.value != 'PASSED' for item in checks):
                    result.passed = False
                    result.runner_error = 'Repair cleanup verification incomplete'
            if not prepared.sources_unchanged():
                result.passed = False
                result.runner_error = 'Original or candidate sources changed during repair verification'
        terminal = prepared.finish('RETEST_PASSED' if result.passed else 'RETEST_FAILED',
                                   result.evidence_paths, 'Verified isolated retest' if result.passed
                                   else 'Repair verification incomplete or failed', runner_exit)
        if result.passed and prepared.record.proposal is not None:
            from engine.repair_chain import read_repair_experiment
            read_repair_experiment(prepared.parent, terminal)
        return result, terminal
    except asyncio.CancelledError:
        prepared.finish('INTERRUPTED', [], 'Repair retest interrupted; original sources untouched')
        raise
    except Exception:
        # A preexisting or partial terminal record remains invalid and cannot be replaced.
        if not (prepared.directory / 'terminal.json').exists():
            prepared.finish('ERROR', [], 'Repair retest or evidence publication unavailable')
        raise
