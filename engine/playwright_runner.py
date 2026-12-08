"""Run exact requested specs with current-run evidence; no agents or invented counts."""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from engine.execution_evidence import read_execution_results
from schemas import TestExecutionResultsModel, ApiFixtureModel
from engine.cleanup_evidence import build_cleanup_plan
from utils.assertion_policy import inspect_assertions
from utils.source_integrity import inspect_source_closure
from engine.managed_process import run_managed
from engine.run_workspace import current_workspace, subprocess_environment
from utils.naming import get_auth_state_path

REPO_ROOT = Path(__file__).resolve().parents[1]


async def execute_suite(specs: dict[str, Path], suite: str, run_id: str, run_dir: Path,
                        base_url: str, use_auth: bool, headless: bool,
                        timeout: float = 240, config_path: Path | None = None,
                        cleanup_fixtures: dict[str, list[ApiFixtureModel]] | None = None) -> dict[str, TestExecutionResultsModel]:
    results = {}
    eligible = {}
    source_closures = {}
    workspace = current_workspace()
    if workspace:
        if workspace.run_id != run_id or workspace.target_url != base_url:
            raise ValueError("Runner identity does not match active workspace")
        workspace.owned(run_dir)
    for check_id, spec in specs.items():
        try:
            if workspace:
                workspace.owned(spec)
            manifest = inspect_assertions(spec.read_text(encoding="utf-8"))
            if manifest.get("quality_passed") is not True:
                results[check_id] = TestExecutionResultsModel(run_id=run_id, unverified_count=1)
                continue
            eligible[check_id] = spec.resolve()
            source_closures[str(spec.resolve())] = {"files": inspect_source_closure(spec)}
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            eligible.pop(check_id, None)
            results[check_id] = TestExecutionResultsModel(
                run_id=run_id, runner_error="Preflight evidence unavailable: " + type(exc).__name__)
    if not eligible:
        return results
    execution_dir = run_dir.resolve() / suite / uuid4().hex
    execution_dir.mkdir(parents=True, exist_ok=True)
    report = execution_dir / "execution.json"
    source_plan = execution_dir / "source-plan.json"
    import json
    source_plan.write_text(json.dumps({"run_id": run_id, "source_closures": source_closures}), encoding="utf-8")
    plan_path = execution_dir / "cleanup-plan.json"
    plan = build_cleanup_plan(run_id, suite, specs, cleanup_fixtures or {})
    plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    env = subprocess_environment()
    env.update(BASE_URL=base_url, USE_AUTH="1" if use_auth else "0", NO_AUTH="0" if use_auth else "1",
               QA_RUN_ID=run_id, QA_RUN_DIR=str(run_dir.resolve()), QA_EVIDENCE_PATH=str(report),
               QA_EXECUTION_ID=execution_dir.name,
               QA_CLEANUP_PLAN_PATH=str(plan_path),
               QA_SOURCE_PLAN_PATH=str(source_plan),
               PLAYWRIGHT_JSON_OUTPUT_NAME=str(execution_dir / "playwright.json"),
               HEADED="0" if headless else "1", PLAYWRIGHT_HEADED="0" if headless else "1")
    if workspace:
        env.update(QA_WORKSPACE_OUTPUT=str(workspace.output),
                   AUTH_STATE_PATH=str(get_auth_state_path(base_url).resolve()))
    cmd = ["npx.cmd" if sys.platform == "win32" else "npx", "playwright", "test",
           *[re.escape(str(spec)) + "$" for spec in eligible.values()],
           "--reporter=json," + str(REPO_ROOT / "validators" / "evidence_reporter.ts")]
    if config_path:
        cmd.extend(["--config", str(config_path)])
    if not headless:
        cmd.append("--headed")
    try:
        # Raw stdout/stderr can contain credentials or customer data; the evidence
        # reporter records structural failure information without copying these logs.
        runner_exit, _ = await run_managed(cmd, env=env, timeout=timeout)
        for check_id, spec in eligible.items():
            results[check_id] = read_execution_results(report, spec, run_id, runner_exit)
            results[check_id].cleanup_plan_path = str(plan_path)
            results[check_id].cleanup_evidence_path = str(report)
    except (OSError, asyncio.TimeoutError, RuntimeError) as exc:
        for check_id in eligible:
            results[check_id] = TestExecutionResultsModel(
                run_id=run_id, runner_error="Runner unavailable or timed out: " + type(exc).__name__)
    return results
