"""Bounded query factory records, deliberately unqualified for repairs."""
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class QueryRecord(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    ordinal: int = Field(ge=0, le=31)
    captured_at_ms: int = Field(gt=0)
    role: str = Field(max_length=128)
    options: dict[str, str | bool | int]
    source: 'QuerySourceRef | None' = None
    receiver_scope: Literal['FIXTURE_PAGE', 'SCOPED_LOCATOR'] = 'FIXTURE_PAGE'
    receiver_id: str | None = None
    object_id: str | None = None

    @model_validator(mode='after')
    def valid_options(self):
        if self.receiver_id is not None:
            UUID(self.receiver_id)
        if self.object_id is not None:
            UUID(self.object_id)
        boolean = {'checked', 'disabled', 'exact', 'expanded', 'includeHidden', 'pressed', 'selected'}
        for key, value in self.options.items():
            if key in boolean and type(value) is bool:
                continue
            if key in {'name', 'description'} and type(value) is str and len(value.encode('utf-8')) <= 1024:
                continue
            if key == 'level' and type(value) is int and 0 < value <= 2**53 - 1:
                continue
            raise ValueError('Unsupported role option')
        return self


def read_query_bindings(owner, spec, report_path, runner_exit):
    """Join one scoped query boundary to one source-attributed failure, not to intent."""
    import hashlib
    import json
    from pathlib import Path
    from engine.execution_evidence import ExecutionEvidence
    from engine.locator_attribution import read_attributed_locators, NATIVE_TYPES
    from utils.failure_observation_codegen import QUERY_SOURCE

    spec, report_path = owner.owned(spec), owner.owned(report_path)
    snapshot = report_path.read_bytes()
    report = ExecutionEvidence.model_validate_json(snapshot)
    attributed = read_attributed_locators(owner, spec, report_path, runner_exit)
    sources = report.source_closures.get(str(spec), {}).get('files', {})
    reviewed_hash = hashlib.sha256(QUERY_SOURCE.read_bytes()).hexdigest()
    bindings = []
    for locator in attributed:
        marker, delegation = locator.instrumentation, locator.delegation
        if (marker is None or locator.options is None or delegation is None
                or delegation.status != 'STATIC_REVIEWED_QUERY_BRIDGE'
                or delegation.bridge is None or delegation.bridge.file != marker.helper_file):
            continue
        attempts = [item for item in report.tests if item.file == str(spec)
                    and item.test_id == locator.test_id and item.retry == locator.retry]
        if len(attempts) != 1:
            raise ValueError('Query attempt not uniquely attributable')
        attempt = attempts[0]
        if len(attempt.queries) != 1:
            continue
        capture = attempt.queries[0]
        helper = owner.owned(Path(capture.helper_file))
        if (capture.run_id != owner.run_id or capture.execution_id != locator.execution_id
                or capture.spec_file != str(spec) or capture.test_id != locator.test_id
                or capture.retry != locator.retry or capture.helper_file != marker.helper_file
                or capture.helper_hash != marker.helper_hash or capture.helper_hash != reviewed_hash
                or sources.get(str(helper)) != reviewed_hash
                or hashlib.sha256(helper.read_bytes()).hexdigest() != reviewed_hash
                or attempt.started_at_ms is None or attempt.completed_at_ms is None
                or not attempt.started_at_ms <= capture.captured_at_ms <= attempt.completed_at_ms
                or any(not attempt.started_at_ms <= item.captured_at_ms <= capture.captured_at_ms
                       for item in capture.records)):
            raise ValueError('Query identity, timing or reviewed capture module changed')
        if capture.status != 'CAPTURED':
            continue
        matching = [item for item in capture.records if item.source is not None
                    and item.source.file == locator.target_file and item.source.id == marker.id]
        if len(matching) != 1:
            continue
        query = matching[0]
        # Validate source options independently, including strict boolean/numeric types.
        expected = QueryRecord(ordinal=0, captured_at_ms=1, role=locator.role, options=locator.options)
        if (query.receiver_scope != 'SCOPED_LOCATOR' or query.receiver_id is None
                or query.role != expected.role
                or json.dumps(query.options, sort_keys=True) != json.dumps(expected.options, sort_keys=True)):
            continue
        bindings.append(QueryBinding(attribution=locator, scope_id=capture.scope_id,
                                     receiver_id=query.receiver_id, query_ordinal=query.ordinal))
    if (report_path.read_bytes() != snapshot
            or any(hashlib.sha256(Path(name).read_bytes()).hexdigest() != value for name, value in sources.items())
            or hashlib.sha256(QUERY_SOURCE.read_bytes()).hexdigest() != reviewed_hash
            or any(hashlib.sha256(NATIVE_TYPES.read_bytes()).hexdigest()
                   != binding.attribution.delegation.native_declaration_hash for binding in bindings)):
        raise ValueError('Query binding inputs changed during validation')
    return bindings


class QuerySourceRef(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    file: str
    id: str = Field(pattern=r'^q[0-9]+$')


class QueryCapture(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    version: Literal[1]
    run_id: str
    execution_id: str
    spec_file: str
    test_id: str
    retry: int = Field(ge=0)
    qualification: Literal['QUERY_FACTORY_ONLY']
    runtime_binding: Literal['UNVERIFIED']
    scope: Literal['REGISTERED_FIXTURE_PAGE']
    scope_id: str
    status: Literal['CAPTURED', 'UNAVAILABLE']
    records: list[QueryRecord] = Field(max_length=32)
    action_status: Literal['NOT_OBSERVED', 'CAPTURED', 'UNAVAILABLE'] = 'NOT_OBSERVED'
    actions: list['ActionInvocation'] = Field(default_factory=list, max_length=32)
    captured_at_ms: int = Field(gt=0)
    helper_file: str
    helper_hash: str = Field(pattern=r'^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def bounded_records(self):
        UUID(self.scope_id)
        if self.status == 'UNAVAILABLE' and self.records:
            raise ValueError('Unavailable capture must discard arguments')
        if self.status == 'CAPTURED' and not self.records:
            raise ValueError('Captured query must contain records')
        if [item.ordinal for item in self.records] != list(range(len(self.records))):
            raise ValueError('Query order is not contiguous')
        if any(item.captured_at_ms > self.captured_at_ms for item in self.records):
            raise ValueError('Query timestamp exceeds capture completion')
        if self.action_status != 'CAPTURED' and self.actions:
            raise ValueError('Unqualified action capture must discard invocations')
        if self.action_status == 'CAPTURED' and (not self.actions or self.status != 'CAPTURED'):
            raise ValueError('Action capture requires query and invocation records')
        if [item.ordinal for item in self.actions] != list(range(len(self.actions))):
            raise ValueError('Action order is not contiguous')
        traces = [item.trace_id for item in self.actions if item.trace_id is not None]
        if len(traces) != len(set(traces)):
            raise ValueError('Duplicate public action trace identities')
        object_ids = [item.object_id for item in self.records if item.object_id is not None]
        if len(object_ids) != len(set(object_ids)):
            raise ValueError('Ambiguous returned object identities')
        for action in self.actions:
            if action.query_ordinal >= len(self.records):
                raise ValueError('Action has no returned query object')
            query = self.records[action.query_ordinal]
            if (query.object_id != action.object_id
                    or not query.captured_at_ms <= action.invoked_at_ms <= action.returned_at_ms <= self.captured_at_ms):
                raise ValueError('Action object or invocation timing mismatch')
        return self


class ActionInvocation(BaseModel):
    """Method return is not native action completion or repair authority."""
    model_config = ConfigDict(extra='forbid', strict=True)
    ordinal: int = Field(ge=0, le=31)
    query_ordinal: int = Field(ge=0, le=31)
    object_id: str
    method: Literal['click', 'dblclick', 'fill', 'check', 'uncheck', 'setChecked',
                    'selectOption', 'press', 'hover', 'dragTo']
    invoked_at_ms: int = Field(gt=0)
    returned_at_ms: int = Field(gt=0)
    invocation: Literal['RETURNED', 'THREW']
    trace_id: str | None = None

    @model_validator(mode='after')
    def valid_object(self):
        UUID(self.object_id)
        if self.trace_id is not None:
            UUID(self.trace_id)
        return self


class ActionStepBinding(BaseModel):
    """Public hierarchy correlation, not caller/intent/native implementation proof."""
    model_config = ConfigDict(extra='forbid', strict=True)
    qualification: Literal['PUBLIC_STEP_ACTION_JOIN_ONLY'] = 'PUBLIC_STEP_ACTION_JOIN_ONLY'
    runtime_binding: Literal['UNVERIFIED'] = 'UNVERIFIED'
    run_id: str
    execution_id: str
    test_id: str
    retry: int = Field(ge=0, le=2)
    scope_id: str
    report_path: str
    report_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    native_file: str
    native_source_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    native_line: int = Field(gt=0)
    native_column: int = Field(gt=0)
    query: QueryRecord
    action: ActionInvocation

    @model_validator(mode='after')
    def valid_trace(self):
        UUID(self.scope_id)
        if self.action.trace_id is None or self.query.object_id != self.action.object_id:
            raise ValueError('Action step requires traced original query object')
        if self.query.ordinal != self.action.query_ordinal:
            raise ValueError('Action step query ordinal mismatch')
        return self


def read_action_step_bindings(owner, spec, report_path, runner_exit):
    """Independently join a unique failed public child to a captured invocation."""
    import hashlib
    from pathlib import Path
    from engine.execution_evidence import ExecutionEvidence
    from engine.failure_observations import read_failure_observations
    from utils.failure_observation_codegen import QUERY_SOURCE
    spec, report_path = owner.owned(spec), owner.owned(report_path)
    snapshot = report_path.read_bytes()
    report = ExecutionEvidence.model_validate_json(snapshot)
    eligible = {(item.test_id, item.retry) for item in
                read_failure_observations(owner, spec, report_path, runner_exit)}
    if not eligible:
        return []
    sources = report.source_closures[str(spec)]['files']
    reviewed = hashlib.sha256(QUERY_SOURCE.read_bytes()).hexdigest()
    bindings = []
    for attempt in report.tests:
        if attempt.file != str(spec) or (attempt.test_id, attempt.retry) not in eligible or len(attempt.queries) != 1:
            continue
        capture = attempt.queries[0]
        helper = owner.owned(Path(capture.helper_file))
        if (capture.run_id != owner.run_id or capture.execution_id != report.execution_id
                or capture.spec_file != str(spec) or capture.test_id != attempt.test_id
                or capture.retry != attempt.retry or capture.helper_hash != reviewed
                or sources.get(str(helper)) != reviewed
                or hashlib.sha256(helper.read_bytes()).hexdigest() != reviewed
                or attempt.started_at_ms is None or attempt.completed_at_ms is None
                or not attempt.started_at_ms <= capture.captured_at_ms <= attempt.completed_at_ms
                or any(not attempt.started_at_ms <= query.captured_at_ms <= capture.captured_at_ms
                       for query in capture.records)):
            raise ValueError('Action step capture identity or source integrity unavailable')
        if capture.status != 'CAPTURED' or capture.action_status != 'CAPTURED':
            continue
        for action in capture.actions:
            if action.trace_id is None:
                continue
            failures = [item for item in attempt.failed_actions if item.trace_id == action.trace_id]
            if len(failures) != 1:
                continue
            native = failures[0]
            if native.file != str(helper) or native.source_hash != reviewed:
                continue  # A custom method's foreign native caller is not this boundary.
            lines = helper.read_bytes().decode('utf-8').splitlines()
            if native.line > len(lines):
                continue
            line = lines[native.line - 1]
            call = 'Reflect.apply(original, locator, args)'
            offset = line.find(call)
            if ('const invoke = () =>' not in line or offset < 0
                    or not offset + 1 <= native.column <= offset + len(call) + 1):
                continue  # The frozen source position must identify this original invocation.
            query = capture.records[action.query_ordinal]
            if query.source is not None and query.source.file not in sources:
                raise ValueError('Action query source marker is outside execution closure')
            bindings.append(ActionStepBinding(run_id=owner.run_id, execution_id=report.execution_id,
                test_id=attempt.test_id, retry=attempt.retry, scope_id=capture.scope_id,
                report_path=str(report_path), report_hash=hashlib.sha256(snapshot).hexdigest(),
                native_file=native.file, native_source_hash=native.source_hash,
                native_line=native.line, native_column=native.column, query=query, action=action))
    if (report_path.read_bytes() != snapshot or hashlib.sha256(QUERY_SOURCE.read_bytes()).hexdigest() != reviewed
            or any(hashlib.sha256(Path(name).read_bytes()).hexdigest() != value for name, value in sources.items())):
        raise ValueError('Action step inputs changed during independent validation')
    return bindings


from engine.locator_attribution import AttributedLocator


class QueryBinding(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    qualification: Literal['SOURCE_QUERY_JOIN_ONLY'] = 'SOURCE_QUERY_JOIN_ONLY'
    runtime_binding: Literal['UNVERIFIED'] = 'UNVERIFIED'
    attribution: AttributedLocator
    scope_id: str
    receiver_id: str
    query_ordinal: int = Field(ge=0, le=31)

    @model_validator(mode='after')
    def valid_identity(self):
        UUID(self.scope_id)
        UUID(self.receiver_id)
        return self
