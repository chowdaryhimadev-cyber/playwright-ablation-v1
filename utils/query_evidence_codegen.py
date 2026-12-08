"""Instrument generated POM source, keeping locator and assertion bytes unchanged."""
import json
import os
from pathlib import Path
import subprocess

from engine.run_workspace import owned_state_path
from utils.failure_observation_codegen import ROOT, QUERY_SOURCE


def bind_spec_actions(source: str) -> str:
    """Bind action calls before fixture installation and source approval."""
    return _bind_actions(source, './_qa/query_evidence')


def _bind_actions(source: str, helper_import: str) -> str:
    process = subprocess.run(['node', str(ROOT / 'validators' / 'action_binding.js')],
                             input=json.dumps({'source': source,
                                               'helper_import': helper_import}).encode(),
                             capture_output=True, timeout=30)
    if process.returncode:
        raise ValueError('Cannot bind generated locator actions')
    return json.loads(process.stdout)['source']


def bind_pom_queries(source: str, pom_file: Path, pages_directory: Path) -> str:
    pom_file = owned_state_path(pom_file)
    shared = owned_state_path(pages_directory / '_qa' / 'query_evidence.ts')
    module = os.path.relpath(shared.with_suffix(''), pom_file.parent).replace(os.sep, '/')
    if not module.startswith('.'): module = './' + module
    process = subprocess.run(['node', str(ROOT / 'validators' / 'query_binding.js')],
                             input=json.dumps({'source': source, 'helper_import': module}).encode(),
                             capture_output=True, timeout=30)
    if process.returncode:
        detail = (process.stderr or process.stdout).decode('utf-8', errors='replace').strip()
        raise ValueError('Cannot bind generated POM query source' + (': ' + detail[:1000] if detail else ''))
    bound = _bind_actions(json.loads(process.stdout)['source'], module)
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_bytes(QUERY_SOURCE.read_bytes())
    return bound
