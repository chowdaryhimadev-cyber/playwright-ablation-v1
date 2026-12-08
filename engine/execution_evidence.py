"""Parse reporter evidence without inferring pass from an exit code or stdout."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from schemas import TestExecutionResultsModel
from utils.assertion_policy import inspect_assertions
from utils.source_integrity import inspect_source_closure
from engine.failure_observations import FailureObservation
from engine.query_evidence import QueryCapture


class EvidenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssertionEvidence(EvidenceModel):
    matcher: str
    meaningful: bool = Field(strict=True)
    provenance: Literal["EXPLICIT_INTENT", "GENERAL_PROPERTY", "OBSERVED_BASELINE"] | None
    failed: bool = Field(strict=True)
    line: int = Field(gt=0, strict=True)
    column: int = Field(gt=0, strict=True)


class PlannedTest(EvidenceModel):
    test_id: str
    file: str
    line: int = Field(gt=0, strict=True)


class FailedAction(EvidenceModel):
    file: str
    source_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    line: int = Field(gt=0, strict=True)
    column: int = Field(gt=0, strict=True)
    trace_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$')


class ExecutedTest(PlannedTest):
    status: Literal["passed", "failed", "timedOut", "skipped", "interrupted"]
    expected_status: Literal["passed", "failed", "skipped"]
    retry: int = Field(ge=0, strict=True)
    assertions: list[AssertionEvidence]
    unmatched_assertions: int = Field(ge=0, strict=True)
    source_unchanged: bool = Field(strict=True)
    started_at_ms: int | None = Field(default=None, gt=0, strict=True)
    completed_at_ms: int | None = Field(default=None, gt=0, strict=True)
    observations: list[FailureObservation] = Field(default_factory=list)
    failed_actions: list[FailedAction] = Field(default_factory=list)
    queries: list[QueryCapture] = Field(default_factory=list, max_length=1)


class ExecutionEvidence(EvidenceModel):
    version: Literal[1]
    run_id: str
    execution_id: str | None = None
    runner_status: Literal["passed", "failed", "timedout", "interrupted"]
    runner_errors: int = Field(ge=0, strict=True)
    planned: list[PlannedTest]
    manifests: dict[str, dict]
    source_closures: dict[str, dict[str, dict[str, str]]]
    tests: list[ExecutedTest]


def read_execution_results(report_path: Path, spec_path: Path, run_id: str,
                           runner_exit: int) -> TestExecutionResultsModel:
    """Exact-file attribution, per-test assertion coverage, and preserved retry outcomes."""
    result = TestExecutionResultsModel(run_id=run_id, exit_code=runner_exit,
                                       runner_exit_code=runner_exit,
                                       evidence_paths=[str(report_path.resolve())])
    try:
        report = ExecutionEvidence.model_validate_json(report_path.read_text(encoding="utf-8"))
        if report.run_id != run_id:
            raise ValueError("Stale run ID")
        if report.runner_errors or report.runner_status in ("interrupted", "timedout"):
            raise ValueError("Runner error or incomplete execution")
        if runner_exit not in (0, 1):
            raise ValueError("Runner crashed")
        if runner_exit == 1 and report.runner_status != "failed":
            raise ValueError("Runner exit contradicts reporter status")
        if runner_exit == 0 and report.runner_status == "failed":
            raise ValueError("Runner status contradicts successful exit")
        target = str(spec_path.resolve())
        closure = report.source_closures.get(target)
        if not closure or closure != {"files": inspect_source_closure(spec_path)}:
            raise ValueError("Runtime source dependencies changed or lack evidence")
        manifest = report.manifests.get(target)
        if not manifest or manifest.get("source_hash") != hashlib.sha256(spec_path.read_bytes()).hexdigest():
            raise ValueError("Source does not match reviewed manifest")
        # Preserve CRLF: the reporter hashes and parses the original source bytes.
        if manifest != inspect_assertions(spec_path.read_bytes().decode("utf-8")):
            raise ValueError("Manifest does not match independent assertion inspection")
        planned = [test for test in report.planned if str(Path(test.file).resolve()) == target]
        expected = {test.test_id for test in planned}
        if len(expected) != len(planned):
            raise ValueError("Duplicate planned test IDs")
        planned_by_id = {test.test_id: test for test in planned}
        declaration_lines = [test["line"] for test in manifest["tests"]]
        if any(declaration_lines.count(test.line) != 1 for test in planned):
            raise ValueError("Planned test does not match a unique source declaration")
        missing_declarations = set(declaration_lines) - {test.line for test in planned}
        result.unverified_count = len(missing_declarations)
        attempts = [test for test in report.tests if str(Path(test.file).resolve()) == target]
        query_helper_hash = hashlib.sha256((Path(__file__).resolve().parents[1]
            / 'test_utils' / 'query_evidence.ts').read_bytes()).hexdigest()
        for attempt in attempts:
            for capture in attempt.queries:
                if (capture.run_id != run_id or capture.execution_id != report.execution_id
                        or capture.spec_file != target or capture.test_id != attempt.test_id
                        or capture.retry != attempt.retry
                        or closure['files'].get(capture.helper_file) != capture.helper_hash
                        or capture.helper_hash != query_helper_hash
                        or attempt.started_at_ms is None or attempt.completed_at_ms is None
                        or not attempt.started_at_ms <= capture.captured_at_ms <= attempt.completed_at_ms
                        or any(not attempt.started_at_ms <= item.captured_at_ms <= capture.captured_at_ms
                               for item in capture.records)):
                    raise ValueError('Query capture identity, timing or helper source mismatch')
        if any(test.test_id not in expected for test in attempts):
            raise ValueError("Unregistered test result")
        if any(test.line != planned_by_id[test.test_id].line for test in attempts):
            raise ValueError("Executed test location contradicts registered plan")
        result.test_count = len(expected)
        if manifest.get("quality_passed") is not True:
            result.unverified_count += len(expected) or 1
        for test_id in expected:
            history = sorted((t for t in attempts if t.test_id == test_id), key=lambda t: t.retry)
            if not history or [t.retry for t in history] != list(range(len(history))) or len(history) > 3:
                raise ValueError("Missing, duplicate, or excessive test attempts")
            test = history[-1]
            if test.status == "skipped" or test.expected_status != "passed":
                result.skip_count += 1
                continue
            if any(t.status != "passed" for t in history[:-1]) and test.status == "passed":
                raise ValueError("Flaky test passed only after retry")
            if not test.source_unchanged or test.unmatched_assertions:
                raise ValueError("Unmatched assertion or changed source")
            declarations = [t for t in manifest["tests"] if t["line"] <= test.line <= t["end_line"]]
            if len(declarations) != 1:
                raise ValueError("Executed test does not match a source declaration")
            for assertion in test.assertions:
                position = (assertion.line, assertion.column)
                matches = [a for a in declarations[0]["assertions"]
                           if (a["start"]["line"], a["start"]["column"]) <= position
                           <= (a["end"]["line"], a["end"]["column"])]
                if len(matches) != 1:
                    raise ValueError("Executed assertion has no unique source declaration")
                declared = matches[0]
                if (assertion.matcher != declared["matcher"]
                        or assertion.provenance != declared["provenance"]
                        or assertion.meaningful != (declared["meaningful"] and declared["awaited"])):
                    raise ValueError("Executed assertion contradicts reviewed source")
            meaningful = [a for a in test.assertions if a.meaningful and a.provenance]
            if not meaningful:
                if test.status != "passed":
                    pw_detail = ""
                    pw_json_path = report_path.parent / "playwright.json"
                    if pw_json_path.exists():
                        try:
                            import re as _re
                            pw_data = json.loads(pw_json_path.read_text(encoding="utf-8", errors="replace"))
                            for _s in pw_data.get("suites", []):
                                for _sp in _s.get("specs", []):
                                    for _t in _sp.get("tests", []):
                                        for _r in _t.get("results", []):
                                            msg = (_r.get("error") or {}).get("message") or ""
                                            if msg:
                                                clean_msg = _re.sub(r"\x1b\[[0-9;]*m", "", msg)
                                                lines = [ln.strip() for ln in clean_msg.splitlines() if ln.strip()]
                                                pw_detail = " | ".join(lines[:3])[:320]
                                                break
                                        if pw_detail:
                                            break
                                    if pw_detail:
                                        break
                                if pw_detail:
                                    break
                        except Exception:
                            pass
                    if pw_detail:
                        raise ValueError(f"{pw_detail} (before behavioral assertion)")
                    raise ValueError("Failure without executed behavioral assertion")
                result.unverified_count += 1
                continue  # No attested behavioral assertions: cannot qualify for pass.
            result.assertions_executed += len(test.assertions)
            if any(a.failed for a in test.assertions):
                result.fail_count += 1
            elif test.status == "passed":
                result.pass_count += 1
            else:
                raise ValueError("Failure without attributable assertion")
        result.passed = bool(result.test_count and result.pass_count == result.test_count
                             and result.skip_count == 0 and result.fail_count == 0
                             and result.unverified_count == 0)
        # Attribute failed checks independently when another spec failed in the same batch.
        result.exit_code = (2 if result.unverified_count or result.skip_count or not result.test_count
                            else 1 if result.fail_count else 0 if result.passed else 2)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        result.passed = False
        result.exit_code = 2
        detail = str(exc).strip()
        result.runner_error = f"{type(exc).__name__}: {detail}" if detail else f"{type(exc).__name__}: invalid or incomplete execution evidence"
    return result
