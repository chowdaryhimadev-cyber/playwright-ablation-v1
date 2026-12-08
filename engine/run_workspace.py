"""Task-local ownership of mutable run artifacts; never change cwd or process globals."""
from __future__ import annotations

import inspect
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class RunWorkspace:
    run_id: str
    target_url: str
    root: Path

    def __post_init__(self):
        if not self.run_id or not self.target_url:
            raise ValueError("Run and target identities are required")
        object.__setattr__(self, "root", self.root.resolve())

    @property
    def handoffs(self) -> Path:
        return self.root / "handoffs"

    @property
    def output(self) -> Path:
        return self.root / "output"

    def owned(self, path: Path) -> Path:
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root):
            raise ValueError("Mutable state path is outside the active run workspace")
        metadata = self.root / "workspace.json"
        if metadata.exists():
            expected = {"version": 1, "run_id": self.run_id, "target_url": self.target_url}
            if json.loads(metadata.read_text(encoding="utf-8")) != expected:
                raise ValueError("Workspace belongs to a different run or target")
        return resolved

    def prepare(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        metadata = self.root / "workspace.json"
        identity = {"version": 1, "run_id": self.run_id, "target_url": self.target_url}
        if metadata.exists() and json.loads(metadata.read_text(encoding="utf-8")) != identity:
            raise ValueError("Workspace belongs to a different run or target")
        if not metadata.exists():
            with metadata.open("x", encoding="utf-8") as stream:
                json.dump(identity, stream, indent=2)


_ACTIVE: ContextVar[RunWorkspace | None] = ContextVar("qa_run_workspace", default=None)


def current_workspace() -> RunWorkspace | None:
    return _ACTIVE.get()


@contextmanager
def workspace_scope(workspace: RunWorkspace | None):
    token = _ACTIVE.set(workspace)
    try:
        yield workspace
    finally:
        _ACTIVE.reset(token)


def artifact_path(path: str | Path) -> Path:
    """Resolve legacy mutable defaults at call time inside the active run."""
    value = Path(path)
    workspace = current_workspace()
    if workspace is None:
        return value
    if value.is_absolute():
        return value
    parts = value.parts
    if not parts:
        return value
    roots = {"qa-artifacts": workspace.handoffs, "output": workspace.output,
             ".staging": workspace.root / ".staging", "playwright": workspace.root / "playwright"}
    if parts[0] not in roots:
        return value
    return workspace.owned(roots[parts[0]].joinpath(*parts[1:]))


def owned_state_path(path: str | Path) -> Path:
    value = artifact_path(path)
    workspace = current_workspace()
    return workspace.owned(value) if workspace else value


def subprocess_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    environment = dict(os.environ)
    owner = current_workspace()
    if owner:
        from utils.naming import get_auth_state_path
        environment.update(BASE_URL=owner.target_url, QA_RUN_ID=owner.run_id,
                           QA_RUN_DIR=str(owner.root), QA_WORKSPACE_OUTPUT=str(owner.output),
                           QA_HANDOFF_DIR=str(owner.handoffs),
                           AUTH_STATE_PATH=str(get_auth_state_path(owner.target_url).resolve()))
    if overrides:
        environment.update(overrides)
    return environment


def workspace_scoped(function):
    """Bind an orchestrator entry point, including tasks spawned by that entry point."""
    if inspect.iscoroutinefunction(function):
        @wraps(function)
        async def asynchronous(self, *args, **kwargs):
            with workspace_scope(getattr(self, "workspace", current_workspace())):
                return await function(self, *args, **kwargs)
        return asynchronous
    @wraps(function)
    def synchronous(self, *args, **kwargs):
        with workspace_scope(getattr(self, "workspace", current_workspace())):
            return function(self, *args, **kwargs)
    return synchronous
