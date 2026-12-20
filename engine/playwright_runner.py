"""Run exact requested specs with current-run evidence; no agents or invented counts."""
from __future__ import annotations

import asyncio
import json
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


def _detect_same_origin_5xx_regression(
    report_path: Path,
    pw_json_path: Path,
    spec_path: Path,
    runner_output: tuple[bytes, bytes] | None,
) -> str | None:
    """Detect same-origin HTTP 5xx regression telemetry from execution evidence or runner output."""
    target = str(spec_path.resolve())
    if report_path.exists():
        try:
            evidence = json.loads(report_path.read_text(encoding="utf-8", errors="replace"))
            for test_entry in evidence.get("tests", []):
                if str(Path(test_entry.get("file", "")).resolve()) != target:
                    continue
                for obs in test_entry.get("observations", []):
                    for ne in obs.get("network_errors", []):
                        if isinstance(ne, dict) and int(ne.get("status") or 0) >= 500:
                            return f"APP_REGRESSION: Backend HTTP 5xx regression detected ({ne.get('status')} {ne.get('url', '')})"
        except Exception:
            pass
    if pw_json_path.exists():
        try:
            pw_data = json.loads(pw_json_path.read_text(encoding="utf-8", errors="replace"))
            for suite_obj in pw_data.get("suites", []):
                for sp in suite_obj.get("specs", []):
                    for t_obj in sp.get("tests", []):
                        for res_obj in t_obj.get("results", []):
                            msg = str((res_obj.get("error") or {}).get("message") or "")
                            if "Backend HTTP 5xx regression detected" in msg or "[QA_APP_REGRESSION_5XX]" in msg:
                                return "APP_REGRESSION: Backend HTTP 5xx regression detected"
        except Exception:
            pass
    if runner_output:
        for chunk in runner_output:
            if not chunk:
                continue
            decoded = chunk.decode("utf-8", errors="replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            if (
                "Backend HTTP 5xx regression detected" in decoded
                or "Fatal backend HTTP 5xx server failure" in decoded
                or "[QA_APP_REGRESSION_5XX]" in decoded
            ):
                return "APP_REGRESSION: Backend HTTP 5xx regression detected"
    return None


async def execute_suite(specs: dict[str, Path], suite: str, run_id: str, run_dir: Path,
                        base_url: str, use_auth: bool, headless: bool,
                        timeout: float = 240, config_path: Path | None = None,
                        cleanup_fixtures: dict[str, list[ApiFixtureModel]] | None = None,
                        storage_state_path: Path | str | None = None,
                        extra_http_headers: dict[str, str] | None = None) -> dict[str, TestExecutionResultsModel]:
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
    pw_json_report = execution_dir / "playwright.json"
    source_plan = execution_dir / "source-plan.json"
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
               PLAYWRIGHT_JSON_OUTPUT_NAME=str(pw_json_report),
               HEADED="0" if headless else "1", PLAYWRIGHT_HEADED="0" if headless else "1")
    if not env.get("PLAYWRIGHT_BASE_URL"):
        env["PLAYWRIGHT_BASE_URL"] = base_url
    if workspace:
        env.update(QA_WORKSPACE_OUTPUT=str(workspace.output),
                   AUTH_STATE_PATH=str(get_auth_state_path(base_url).resolve()))
    if storage_state_path is not None:
        resolved_ss = str(Path(storage_state_path).resolve())
        env["PLAYWRIGHT_STORAGE_STATE"] = resolved_ss
        env["AUTH_STATE_PATH"] = resolved_ss
    if extra_http_headers is not None:
        if not isinstance(extra_http_headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in extra_http_headers.items()
        ):
            raise ValueError("extra_http_headers must be a dict[str, str]")
        if extra_http_headers:
            env["EXTRA_HTTP_HEADERS"] = json.dumps(extra_http_headers)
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
        runner_exit, runner_output = await run_managed(cmd, env=env, timeout=timeout)
        for check_id, spec in eligible.items():
            res = read_execution_results(report, spec, run_id, runner_exit)
            res.cleanup_plan_path = str(plan_path)
            res.cleanup_evidence_path = str(report)
            reg_msg = _detect_same_origin_5xx_regression(report, pw_json_report, spec, runner_output)
            if reg_msg:
                res.passed = False
                if res.exit_code == 0:
                    res.exit_code = 1
                res.fail_count = max(1, res.fail_count)
                if not res.runner_error:
                    res.runner_error = reg_msg
                elif "APP_REGRESSION" not in res.runner_error:
                    res.runner_error = f"{reg_msg} | {res.runner_error}"
            results[check_id] = res
    except (OSError, asyncio.TimeoutError, RuntimeError) as exc:
        for check_id in eligible:
            results[check_id] = TestExecutionResultsModel(
                run_id=run_id, runner_error="Runner unavailable or timed out: " + type(exc).__name__)
    return results
