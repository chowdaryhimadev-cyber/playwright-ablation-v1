"""Load exactly one owned terminal run; never infer completion from log output."""
import hashlib
import json
import re
import os
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from engine.run_workspace import RunWorkspace
from engine.verdict import RunVerdict, aggregate_verdict


PDF_NAME = 'Requirements_Traceability_Matrix.pdf'
BASE_FILES = {'verdict.json', 'output/report.html', 'output/report_state.json'}


class ReportPublication(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    version: Literal[1]
    run_id: str
    exit_code: Literal[0, 1, 2]
    mode: Literal['COMPLETE', 'DIAGNOSTIC']
    sha256: dict[str, str]


def invalidate_publication(owner: RunWorkspace):
    owner.owned(owner.output / 'publication.json').unlink(missing_ok=True)


def _validate_publication(owner: RunWorkspace, verdict: RunVerdict):
    marker = owner.owned(owner.output / 'publication.json')
    snapshot = marker.read_bytes()
    publication = ReportPublication.model_validate_json(snapshot)
    required = BASE_FILES | ({'output/' + PDF_NAME} if publication.mode == 'COMPLETE' else set())
    if (publication.run_id != owner.run_id or publication.exit_code != verdict.exit_code
            or set(publication.sha256) != required
            or (publication.mode == 'DIAGNOSTIC' and verdict.exit_code != 2)):
        raise ValueError('Invalid report publication identity or inventory')
    for relative, digest in publication.sha256.items():
        payload = owner.owned(owner.root / relative).read_bytes()
        if not payload or not re.fullmatch('[0-9a-f]{64}', digest) or hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError('Final artifact differs from publication')
    if marker.read_bytes() != snapshot:
        raise ValueError('Publication changed during validation')


def publish_run_report(owner: RunWorkspace, diagnostic: bool = False):
    """Commit last; readers reject partial files until the atomic marker exists."""
    invalidate_publication(owner)
    verdict, _ = _load_owned_report(owner, publication_required=False)
    if diagnostic and verdict.exit_code != 2:
        raise ValueError('Diagnostics cannot attest successful execution')
    files = BASE_FILES | (set() if diagnostic else {'output/' + PDF_NAME})
    hashes = {}
    for relative in sorted(files):
        path = owner.owned(owner.root / relative)
        # Windows _commit/fsync requires a writable descriptor, even for unchanged bytes.
        with path.open('r+b') as stream:
            payload = stream.read()
            if not payload:
                raise ValueError('Empty final artifact')
            os.fsync(stream.fileno())
        hashes[relative] = hashlib.sha256(payload).hexdigest()
    publication = ReportPublication(version=1, run_id=owner.run_id, exit_code=verdict.exit_code,
                                    mode='DIAGNOSTIC' if diagnostic else 'COMPLETE', sha256=hashes)
    marker = owner.owned(owner.output / 'publication.json')
    temporary = marker.with_name('.publication-' + uuid4().hex + '.tmp')
    try:
        with temporary.open('xb') as stream:
            stream.write(publication.model_dump_json().encode('utf-8'))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(marker)
        _validate_publication(owner, verdict)
    except BaseException:
        invalidate_publication(owner)
        raise
    finally:
        temporary.unlink(missing_ok=True)


def run_root(artifacts: Path, run_id: str) -> Path:
    if not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('Invalid run identity')
    root = (artifacts / run_id).resolve()
    if not root.is_relative_to(artifacts.resolve()):
        raise ValueError('Run path escapes artifact root')
    return root


def load_run_report(artifacts: Path, run_id: str, target_url: str | None = None):
    root = run_root(artifacts, run_id)
    identity = json.loads((root / 'workspace.json').read_text(encoding='utf-8'))
    if not isinstance(identity, dict):
        raise ValueError('Malformed workspace identity')
    if identity.get('version') != 1 or identity.get('run_id') != run_id:
        raise ValueError('Foreign workspace identity')
    if target_url is not None and identity.get('target_url') != target_url.rstrip('/'):
        raise ValueError('Foreign target identity')
    owner = RunWorkspace(run_id, identity['target_url'], root)
    return _load_owned_report(owner)


def _load_owned_report(owner: RunWorkspace, publication_required: bool = True):
    root, run_id = owner.root, owner.run_id
    marker = owner.owned(owner.output / 'publication.json')
    snapshot = marker.read_bytes() if publication_required else None
    verdict = RunVerdict.model_validate_json(owner.owned(root / 'verdict.json').read_text(encoding='utf-8'))
    if verdict.run_id != run_id:
        raise ValueError('Foreign verdict identity')
    records = [record for checks in verdict.outcomes_by_suite.values() for record in checks]
    required = {suite: [check.check_id for check in checks] for suite, checks in verdict.outcomes_by_suite.items()}
    rebuilt = aggregate_verdict(run_id, required, records, root)
    if (rebuilt.exit_code != verdict.exit_code or rebuilt.counts != verdict.counts
            or rebuilt.outcomes_by_suite != verdict.outcomes_by_suite):
        raise ValueError('Invalid or incomplete verdict evidence')
    report = owner.owned(owner.output / 'report.html')
    state = json.loads(owner.owned(owner.output / 'report_state.json').read_text(encoding='utf-8'))
    if not isinstance(state, dict):
        raise ValueError('Malformed report state')
    if any(state.get(key) != value for key, value in verdict.model_dump(mode='json').items()):
        raise ValueError('Report state disagrees with verdict')
    if state.get('results') != [record.model_dump(mode='json') for record in records]:
        raise ValueError('Report rows disagree with verdict')
    summary = dict(total=len(records), passed=verdict.counts['PASSED'], failed=verdict.counts['FAILED'],
                   incomplete=sum(count for outcome, count in verdict.counts.items()
                                  if outcome not in ('PASSED', 'FAILED')))
    if any(type(state.get(key)) is not int or state[key] != value for key, value in summary.items()):
        raise ValueError('Report summary disagrees with verdict')
    if state.get('html_sha256') != hashlib.sha256(report.read_bytes()).hexdigest():
        raise ValueError('Report bytes disagree with publication state')
    if publication_required:
        _validate_publication(owner, verdict)
        if marker.read_bytes() != snapshot:
            raise ValueError('Publication changed while reading report')
    return verdict, report


def read_run_report_html(artifacts: Path, run_id: str) -> str:
    """Serve captured verified bytes, not a path reopened after validation."""
    _, report = load_run_report(artifacts, run_id)
    marker = report.with_name('publication.json')
    snapshot = marker.read_bytes()
    publication = ReportPublication.model_validate_json(snapshot)
    payload = report.read_bytes()
    if (hashlib.sha256(payload).hexdigest() != publication.sha256['output/report.html']
            or marker.read_bytes() != snapshot):
        raise ValueError('HTML changed before serving')
    return payload.decode('utf-8')


def completion_status(artifacts: Path, run_id: str, target_url: str, child_exit: int):
    """An exit zero without matching owned artifacts is incomplete, not success."""
    try:
        verdict, _ = load_run_report(artifacts, run_id, target_url)
        if verdict.exit_code != child_exit:
            raise ValueError('Child exit disagrees with verdict')
        return child_exit, verdict.counts, ''
    except (OSError, ValueError, KeyError, TypeError):
        return 2, {}, 'Terminal run evidence unavailable or inconsistent'
