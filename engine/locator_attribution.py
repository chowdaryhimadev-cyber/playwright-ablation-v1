"""Join an exact failed native action to its frozen POM and observed test attempt."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from engine.failure_observations import read_failure_observations
from engine.run_workspace import RunWorkspace

INSPECTOR = Path(__file__).resolve().parents[1] / 'validators' / 'locator_attribution.js'
NATIVE_TYPES = INSPECTOR.parent.parent / 'node_modules' / 'playwright-core' / 'types' / 'types.d.ts'


class DelegationWrapper(BaseModel):
    model_config = ConfigDict(extra='forbid')
    file: str
    source_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)


class ReviewedQueryBridge(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    file: str
    source_hash: str = Field(pattern=r'^[a-f0-9]{64}$')


class StaticDelegation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['STATIC_IDENTITY_FORWARDING', 'STATIC_REVIEWED_QUERY_BRIDGE']
    runtime_binding: Literal['UNVERIFIED']
    terminal_receiver: str
    native_interface: Literal['Page', 'Locator']
    native_declaration_file: str
    native_declaration_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    wrappers: list[DelegationWrapper] = Field(max_length=4)
    bridge: ReviewedQueryBridge | None = None


class QueryInstrumentation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^q[0-9]+$')
    helper_file: str
    helper_hash: str = Field(pattern=r'^[a-f0-9]{64}$')


class LocatorSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['ATTRIBUTED']
    target_file: str
    target_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)
    offset_unit: Literal['UTF16_CODE_UNIT']
    locator_text: str
    role: str
    name: str
    action: Literal['click', 'dblclick', 'fill', 'check', 'uncheck', 'setChecked',
                    'selectOption', 'press', 'hover', 'dragTo']
    delegation: StaticDelegation | None = None
    instrumentation: QueryInstrumentation | None = None
    options: dict[str, str | bool | int] | None = None


class AttributedLocator(LocatorSource):
    version: Literal[1] = 1
    run_id: str
    execution_id: str
    test_id: str
    retry: int = Field(ge=0, le=2, strict=True)
    report_path: str
    report_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    snapshot_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    action_file: str
    action_line: int = Field(gt=0, strict=True)
    action_column: int = Field(gt=0, strict=True)


def inspect_locator_source(spec: Path, source: Path, line: int, column: int,
                           sources: dict[str, str]) -> LocatorSource | None:
    process = subprocess.run(['node', str(INSPECTOR)],
        input=json.dumps({'spec': str(spec.resolve()), 'file': str(source.resolve()),
                          'line': line, 'column': column, 'sources': sources}).encode(),
        capture_output=True, timeout=30)
    if process.returncode:
        raise ValueError('Locator source attribution unavailable')
    data = json.loads(process.stdout)
    if data == {'status': 'UNSUPPORTED'}:
        return None
    result = LocatorSource.model_validate(data)
    from utils.failure_observation_codegen import QUERY_SOURCE
    query_hash = hashlib.sha256(QUERY_SOURCE.read_bytes()).hexdigest()
    if result.instrumentation is not None and (result.instrumentation.helper_hash != query_hash
            or sources.get(result.instrumentation.helper_file) != query_hash):
        raise ValueError('Query instrumentation helper changed')
    if result.delegation is not None:
        delegate = result.delegation
        if (Path(delegate.native_declaration_file).resolve() != NATIVE_TYPES.resolve()
                or hashlib.sha256(NATIVE_TYPES.read_bytes()).hexdigest() != delegate.native_declaration_hash
                or any(sources.get(item.file) != item.source_hash for item in delegate.wrappers)):
            raise ValueError('Delegation declaration or wrapper evidence changed')
        if delegate.bridge is not None and (delegate.bridge.source_hash != query_hash
                or sources.get(delegate.bridge.file) != query_hash):
            raise ValueError('Reviewed query bridge changed')
    return result


def read_attributed_locators(owner: RunWorkspace, spec: Path, report_path: Path,
                             runner_exit: int) -> list[AttributedLocator]:
    from engine.execution_evidence import ExecutionEvidence
    spec, report_path = owner.owned(spec), owner.owned(report_path)
    snapshot = report_path.read_bytes()
    report = ExecutionEvidence.model_validate_json(snapshot)
    observations = read_failure_observations(owner, spec, report_path, runner_exit)
    eligible = {(item.test_id, item.retry): item for item in observations}
    if not eligible:
        return []
    sources = report.source_closures[str(spec)]['files']
    results = []
    for attempt in report.tests:
        if str(Path(attempt.file).resolve()) != str(spec):
            continue
        observation = eligible.get((attempt.test_id, attempt.retry))
        if observation is None:
            continue
        # More than one failing native call cannot establish one repair target.
        if len(attempt.failed_actions) != 1:
            continue
        action = attempt.failed_actions[0]
        source = owner.owned(Path(action.file))
        if (sources.get(str(source)) != action.source_hash
                or hashlib.sha256(source.read_bytes()).hexdigest() != action.source_hash):
            raise ValueError('Failed action source does not match frozen execution')
        attributed = inspect_locator_source(spec, source, action.line, action.column, sources)
        if attributed is None:
            continue
        target = owner.owned(Path(attributed.target_file))
        if (sources.get(str(target)) != attributed.target_hash
                or hashlib.sha256(target.read_bytes()).hexdigest() != attributed.target_hash):
            raise ValueError('Attributed locator target changed')
        results.append(AttributedLocator(**attributed.model_dump(), run_id=owner.run_id,
            execution_id=observation.execution_id, test_id=attempt.test_id, retry=attempt.retry,
            report_path=str(report_path), report_hash=hashlib.sha256(snapshot).hexdigest(),
            snapshot_hash=observation.snapshot_hash, action_file=str(source),
            action_line=action.line, action_column=action.column))
    if (report_path.read_bytes() != snapshot
            or any(hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected
                   for path, expected in sources.items())):
        raise ValueError('Attribution report or dependencies changed during validation')
    if any(item.delegation is not None and hashlib.sha256(NATIVE_TYPES.read_bytes()).hexdigest()
           != item.delegation.native_declaration_hash for item in results):
        raise ValueError('Native type declaration changed during attribution')
    return results
