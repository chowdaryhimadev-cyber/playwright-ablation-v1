"""Bind owned UI generators to a bounded, ejected failure observation fixture."""
import json
import subprocess
import os
from pathlib import Path

from engine.run_workspace import owned_state_path, current_workspace

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'test_utils' / 'failure_observation.ts'
QUERY_SOURCE = ROOT / 'test_utils' / 'query_evidence.ts'


def bind_failure_observation(code: str, spec_directory: Path,
                             validation_directory: Path | None = None) -> str:
    helper = owned_state_path(spec_directory / '_qa' / 'failure_observation.ts')
    process = subprocess.run(['node', str(ROOT / 'validators' / 'observation_binding.js')],
                             input=json.dumps({'source': code,
                                               'helper_import': './_qa/failure_observation'}).encode(),
                             capture_output=True, timeout=30)
    if process.returncode:
        raise ValueError('Cannot bind failure observation to this test fixture provider')
    bound = json.loads(process.stdout)['source']
    content = SOURCE.read_bytes()
    workspace = current_workspace()
    shared = owned_state_path(workspace.output / 'pages' / '_qa' / 'query_evidence.ts') if workspace else helper.with_name('query_evidence.ts')
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_bytes(QUERY_SOURCE.read_bytes())
    destinations = {helper}
    if validation_directory is not None:
        # The existing AST gate projects staged specs into canonical suite folders.
        # Bind the same dependency bytes there and in the actual promoted folder.
        destinations.add(owned_state_path(validation_directory / '_qa' / 'failure_observation.ts'))
    for destination in destinations:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        facade = destination.with_name('query_evidence.ts')
        if facade != shared:
            module = os.path.relpath(shared.with_suffix(''), facade.parent).replace(os.sep, '/')
            if not module.startswith('.'): module = './' + module
            facade.write_text('export * from ' + json.dumps(module) + ';\n', encoding='utf-8')
    return bound
