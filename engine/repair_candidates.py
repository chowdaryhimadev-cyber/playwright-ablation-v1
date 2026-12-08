"""Inventory observed semantic targets; never authorize replacement equivalence."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field
from yaml.events import AliasEvent
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from engine.failure_observations import read_failure_observations
from engine.locator_attribution import AttributedLocator, read_attributed_locators
from engine.run_workspace import RunWorkspace

# Native snapshot keys use quoted accessible names. Unsupported key forms do
# not provide targets. Backslash escapes are decoded as native KeyParser does,
# not interpreted as JSON/YAML control sequences.
KEY = re.compile(r'^([a-z][a-z0-9]*) "((?:[^"\\]|\\.)*)"(?: \[[a-z]+(?:=[a-z0-9.-]+)?\])*$')


class ObservedCandidate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    qualification: Literal['UNQUALIFIED'] = 'UNQUALIFIED'
    role: str
    name: str
    tree_path: list[int]
    line: int = Field(gt=0, strict=True)


class CandidateInventory(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1] = 1
    attribution: AttributedLocator
    observation_phase: Literal['TEST_TEARDOWN'] = 'TEST_TEARDOWN'
    candidates: list[ObservedCandidate]


class ObservedRepairProposal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    qualification: Literal['EXPERIMENT_ONLY'] = 'EXPERIMENT_ONLY'
    inventory: CandidateInventory
    selected: ObservedCandidate
    candidate_hash: str = Field(pattern=r'^[a-f0-9]{64}$')


def observed_name_edit(inventory: CandidateInventory, selected: ObservedCandidate) -> bytes:
    import json
    import subprocess
    if (selected not in inventory.candidates or selected.role != inventory.attribution.role
            or selected.name == inventory.attribution.name
            or sum(item.role == selected.role and item.name == selected.name
                   for item in inventory.candidates) != 1):
        raise ValueError('Observed candidate absent, unchanged or ambiguous')
    attribution = inventory.attribution
    inspector = Path(__file__).resolve().parents[1] / 'validators' / 'observed_repair.js'
    process = subprocess.run(['node', str(inspector)], input=json.dumps({
        'file': attribution.target_file, 'hash': attribution.target_hash,
        'start': attribution.start, 'end': attribution.end, 'locator': attribution.locator_text,
        'role': attribution.role, 'old_name': attribution.name, 'name': selected.name,
    }).encode(), capture_output=True, timeout=30)
    if process.returncode:
        raise ValueError('Observed name edit unavailable')
    return json.loads(process.stdout)['candidate'].encode('utf-8')


def snapshot_candidates(snapshot: str, role: str) -> list[ObservedCandidate]:
    """Read sequence node labels, excluding text, properties and scalar values."""
    if len(snapshot.encode('utf-8')) > 128 * 1024:
        raise ValueError('Candidate snapshot exceeds capture limit')
    try:
        # Reject aliases before composition to prevent expansion/shared-node
        # ambiguity. Bound parser nesting before recursive composition.
        depth = events = 0
        for event in yaml.parse(snapshot, Loader=yaml.SafeLoader):
            events += 1
            if isinstance(event, AliasEvent) or events > 20000:
                raise ValueError('Candidate snapshot alias or event limit')
            if isinstance(event, (yaml.events.SequenceStartEvent, yaml.events.MappingStartEvent)):
                depth += 1
                if depth > 32:
                    raise ValueError('Candidate snapshot depth limit')
            elif isinstance(event, (yaml.events.SequenceEndEvent, yaml.events.MappingEndEvent)):
                depth -= 1
        root = yaml.compose(snapshot, Loader=yaml.SafeLoader)
    except yaml.YAMLError as error:
        raise ValueError('Candidate snapshot syntax unavailable') from error
    if not isinstance(root, SequenceNode):
        raise ValueError('Candidate snapshot must be a sequence')
    found = []

    def label(node: ScalarNode, path: list[int]) -> None:
        if node.tag != 'tag:yaml.org,2002:str':
            return
        matched = KEY.fullmatch(node.value)
        if matched is None or matched[1] != role:
            return
        name = re.sub(r'\\(.)', r'\1', matched[2])
        name = ' '.join(name.split())
        if name and '[REDACTED]' not in name:
            found.append(ObservedCandidate(role=matched[1], name=name,
                                           tree_path=path, line=node.start_mark.line + 1))

    def walk(sequence: SequenceNode, path: list[int]) -> None:
        for index, item in enumerate(sequence.value):
            current = [*path, index]
            if isinstance(item, ScalarNode):
                label(item, current)
            elif isinstance(item, MappingNode):
                for pair_index, (key, value) in enumerate(item.value):
                    if not isinstance(key, ScalarNode):
                        continue
                    # Text and metadata values can contain arbitrary strings
                    # resembling nodes. Never recurse into those values.
                    if key.value == 'text' or key.value.startswith('/'):
                        continue
                    label(key, [*current, pair_index])
                    if isinstance(value, SequenceNode):
                        walk(value, [*current, pair_index])
    walk(root, [])
    return found


def read_candidate_inventories(owner: RunWorkspace, spec: Path, report_path: Path,
                              runner_exit: int) -> list[CandidateInventory]:
    spec, report_path = owner.owned(spec), owner.owned(report_path)
    report_bytes = report_path.read_bytes()
    report_hash = hashlib.sha256(report_bytes).hexdigest()
    attributions = read_attributed_locators(owner, spec, report_path, runner_exit)
    observations = read_failure_observations(owner, spec, report_path, runner_exit)
    by_attempt = {(item.execution_id, item.test_id, item.retry): item for item in observations}
    inventories = []
    for attribution in attributions:
        observation = by_attempt.get((attribution.execution_id, attribution.test_id, attribution.retry))
        if (observation is None or observation.snapshot_hash != attribution.snapshot_hash
                or attribution.report_hash != report_hash or attribution.run_id != owner.run_id):
            raise ValueError('Candidate observation and source attribution disagree')
        inventories.append(CandidateInventory(attribution=attribution,
            candidates=snapshot_candidates(observation.snapshot, attribution.role)))
    # Revalidate all sources and both independently parsed inputs after parsing.
    if (report_path.read_bytes() != report_bytes
            or read_attributed_locators(owner, spec, report_path, runner_exit) != attributions):
        raise ValueError('Candidate evidence changed during inventory')
    return inventories
