"""Validate live failed-test observations before exposing them to repair planning."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from engine.run_workspace import RunWorkspace


class FailureObservation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    run_id: str
    execution_id: str
    spec_file: str
    test_id: str
    retry: int = Field(ge=0, le=2, strict=True)
    phase: Literal['TEST_TEARDOWN']
    status: Literal['CAPTURED', 'UNAVAILABLE']
    captured_at_ms: int = Field(gt=0, strict=True)
    snapshot: str = Field(max_length=128 * 1024)
    snapshot_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    helper_file: str
    helper_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    redacted: bool = Field(strict=True)
    reason: str
    console_errors: list[str] = Field(default_factory=list)
    page_errors: list[str] = Field(default_factory=list)
    network_errors: list[dict] = Field(default_factory=list)


def read_failure_observations(owner: RunWorkspace, spec: Path, report_path: Path,
                              runner_exit: int) -> list[FailureObservation]:
    from engine.execution_evidence import ExecutionEvidence
    from utils.assertion_policy import inspect_assertions
    from utils.source_integrity import inspect_source_closure
    from utils.failure_observation_codegen import SOURCE
    spec, report_path = owner.owned(spec), owner.owned(report_path)
    report_bytes = report_path.read_bytes()
    source_bytes = spec.read_bytes()
    report = ExecutionEvidence.model_validate_json(report_bytes)
    if (runner_exit not in (0, 1) or report.run_id != owner.run_id or report.runner_errors
            or report.runner_status not in {'passed', 'failed'}
            or report.runner_status != ('passed' if runner_exit == 0 else 'failed')
            or not report.execution_id or not re.fullmatch(r'[a-f0-9]{32}', report.execution_id)
            or report_path.parent.name != report.execution_id):
        raise ValueError('Observation execution identity unavailable')
    key = str(spec)
    tests = [item for item in report.tests if str(Path(item.file).resolve()) == key]
    if not any(item.observations for item in tests):
        return []  # Absence cannot authorize a locator; avoid duplicate source-inspector work.
    manifest = inspect_assertions(source_bytes.decode('utf-8'))
    closure = inspect_source_closure(spec)
    if (manifest.get('quality_passed') is not True or report.manifests.get(key) != manifest
            or report.source_closures.get(key) != {'files': closure}):
        raise ValueError('Observation source revision changed')
    planned = [item for item in report.planned if str(Path(item.file).resolve()) == key]
    test_ids = {item.test_id for item in planned}
    if len(test_ids) != len(planned) or any(item.test_id not in test_ids for item in tests):
        raise ValueError('Observation test attribution invalid')
    verified = []
    for test_id in test_ids:
        declaration = next(item for item in planned if item.test_id == test_id)
        declared = [item for item in manifest['tests']
                    if item['line'] <= declaration.line <= item['end_line']]
        if len(declared) != 1:
            raise ValueError('Observation test has no source declaration')
        attempts = sorted((item for item in tests if item.test_id == test_id), key=lambda item: item.retry)
        if ([item.retry for item in attempts] != list(range(len(attempts)))
                or not attempts or len(attempts) > 3):
            raise ValueError('Observation retry history incomplete')
        for attempt in attempts:
            if (not attempt.source_unchanged or attempt.unmatched_assertions or len(attempt.observations) > 1
                    or attempt.line != declaration.line):
                raise ValueError('Observation source or capture multiplicity invalid')
            for observation in attempt.observations:
                helper = owner.owned(Path(observation.helper_file))
                if (observation.run_id != owner.run_id or observation.execution_id != report.execution_id
                        or observation.spec_file != key or observation.test_id != test_id
                        or observation.retry != attempt.retry or attempt.expected_status != 'passed'
                        or attempt.status not in {'failed', 'timedOut', 'interrupted'}
                        or attempt.started_at_ms is None or attempt.completed_at_ms is None
                        or not attempt.started_at_ms <= observation.captured_at_ms <= attempt.completed_at_ms
                        or observation.helper_hash != closure.get(str(helper))
                        or observation.helper_hash != hashlib.sha256(SOURCE.read_bytes()).hexdigest()
                        or hashlib.sha256(helper.read_bytes()).hexdigest() != observation.helper_hash
                        or len(observation.snapshot.encode()) > 128 * 1024
                        or hashlib.sha256(observation.snapshot.encode()).hexdigest() != observation.snapshot_hash):
                    raise ValueError('Observation attempt, timing or content integrity invalid')
                if (observation.status == 'CAPTURED' and not observation.redacted
                        and '[REDACTED]' not in observation.snapshot
                        and not observation.reason and observation.snapshot.strip()):
                    verified.append(observation)
    if report_path.read_bytes() != report_bytes or spec.read_bytes() != source_bytes:
        raise ValueError('Observation inputs changed during validation')
    return verified
