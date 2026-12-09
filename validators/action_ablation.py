"""
validators/action_ablation.py
=============================
Mutation-style Action Ablation Verifier for generated Playwright specs.

Given a compiled `.spec.ts` (and its Page Object) that already PASSED normal
Playwright execution, creates ablated copies where state-mutating action steps
are neutralized while preserving `page.goto(...)` and leading login-setup steps:
  - `full_workflow`   : neutralizes all non-login workflow actions.
  - `business_action` : selectively neutralizes core business mutations
                        (create/fill/toggle/add/delete/submit) while leaving
                        pure navigation links intact so navigation-only
                        assertions are exposed as `SURVIVED`.

Classifies each run cleanly:
  - KILLED   : Normal test PASSED and ablated test FAILED on a workflow assertion.
  - SURVIVED : Normal test PASSED and ablated test ALSO PASSED (vacuous assertion).
  - ERROR    : Infrastructure/timeout/browser crash (NEVER classified as KILLED).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any


_LOGIN_FILL_RE = re.compile(r"(?:user(?:name)?|email|login|pass(?:word|code)?|pin)", re.I)
_LOGIN_CLICK_RE = re.compile(r"(?:login|log_?in|sign_?in|auth(?:enticate)?)", re.I)
_ACTION_CALL_RE = re.compile(
    r"^\s*await\s+(?:this\.(?P<prop>[A-Za-z0-9_]+)|(?P<page>page))\.(?P<method>click|dblclick|fill|pressSequentially|press|selectOption|check|uncheck|hover|dragTo|setInputFiles)\s*\("
)
_SPEC_ACTION_CALL_RE = re.compile(
    r"^\s*await\s+(?!page\.goto\b)(?P<target>.+?)\.(?P<method>click|dblclick|fill|pressSequentially|press|selectOption|check|uncheck|hover|dragTo|setInputFiles|executeWorkflow|executeStep\d+)\s*\("
)
_POM_EXEC_METHOD_RE = re.compile(r"\basync\s+(executeWorkflow|executeStep\d+)\s*\(")
_NAV_ONLY_PROP_RE = re.compile(
    r"(?:link|nav|menu|home|products|cart|viewCart|completed|active|all|back|tab|header|footer)$",
    re.I,
)
_BUSINESS_CLICK_PROP_RE = re.compile(
    r"(?:add|delete|remove|toggle|complete|submit|finish|checkout|save|create|update|confirm|clear|continue|search|apply|button)",
    re.I,
)
_INFRA_ERROR_RE = re.compile(
    r"(?:browserType\.launch|Executable doesn't exist|Host system is missing dependencies|"
    r"No tests found|Cannot find module|SyntaxError|ReferenceError:\s*require is not defined|"
    r"Missing required external fixture env var:|"
    r"Please run the following command to download new browsers|"
    r"Target page, context or browser has been closed|Browser closed|"
    r"ERR_CONNECTION_REFUSED|ERR_NAME_NOT_RESOLVED|ECONNREFUSED|net::ERR_|"
    r"page\.goto: Timeout \d+ms exceeded|\b50[0234]\b.*(?:Bad Gateway|Service Unavailable|Internal Server Error))",
    re.I,
)
_COMPILE_OR_RUNTIME_CRASH_RE = re.compile(
    r"(?:(?:^|\n)\s*(?:ReferenceError|TypeError|SyntaxError|TSError)\s*:|"
    r"\bTS\d{4}\s*:|Transform failed|Error transforming|Unexpected token)",
    re.I,
)
_COUPLED_ACTION_TIMEOUT_RE = re.compile(
    r"(?:locator\.(?:click|hover|fill|selectOption|check|press):.*(?:Test timeout of \d+ms exceeded|Timeout \d+ms exceeded)|Test timeout of \d+ms exceeded)",
    re.I,
)
_LOCATOR_ACTION_TIMEOUT_RE = re.compile(
    r"locator\.(?:click|hover|fill|selectOption|check|press|waitFor):.*(?:Test timeout of \d+ms exceeded|Timeout \d+ms exceeded)",
    re.I,
)
_SPEC_EXPECT_TIMEOUT_RE = re.compile(r"timeout\s*:\s*(\d+)")


def compute_ablation_test_timeout_ms(spec_code: str) -> int:
    """Compute Playwright test timeout for ablation with headroom above any spec expect timeout."""
    max_expect_ms = max(
        (int(m.group(1)) for m in _SPEC_EXPECT_TIMEOUT_RE.finditer(spec_code or "")),
        default=0,
    )
    return max(45_000, max_expect_ms + 20_000)


def classify_ablation_outcome(returncode: int, combined_output: str) -> tuple[str, bool]:
    """Return (verdict, coupled_action_timeout) distinguishing genuine expect() timeouts from infra/crash/coupled errors."""
    if returncode == 0:
        return "SURVIVED", False
    if _INFRA_ERROR_RE.search(combined_output) or _COMPILE_OR_RUNTIME_CRASH_RE.search(combined_output):
        return "ERROR", False
    has_assertion_fail = bool(_ASSERTION_FAIL_RE.search(combined_output))
    has_locator_action_timeout = bool(_LOCATOR_ACTION_TIMEOUT_RE.search(combined_output))
    if has_assertion_fail and not has_locator_action_timeout:
        return "KILLED", False
    if _COUPLED_ACTION_TIMEOUT_RE.search(combined_output):
        return "ERROR", True
    if any(tok in combined_output for tok in ("expect(", "toBe", "toHave", "toContain", "toMatch")):
        return "KILLED", False
    return "ERROR", False
_DEST_URL_REGEX_RE = re.compile(r"toHaveURL\(\s*/((?:\\/|[^/\n])+)/[a-z]*\s*\)")
_DEST_URL_STR_RE = re.compile(r"toHaveURL\(\s*['\"]([^'\"]+)['\"]\s*\)")
_ASSERTION_FAIL_RE = re.compile(
    r"(?:expect\([^\n]+\)\.(?:not\.)?[a-zA-Z]+\([^\n]*\)|Error:\s*expect\([^\n]+)",
    re.I,
)


def _find_login_prefix_end(action_lines: list[str]) -> int:
    """
    Return the index *after* a leading login-setup prefix if one exists AND
    there is at least one state-mutating action after it; otherwise return 0.
    """
    saw_cred_fill = False
    for idx, line in enumerate(action_lines):
        if ".fill(" in line and _LOGIN_FILL_RE.search(line):
            saw_cred_fill = True
        elif saw_cred_fill and (".click(" in line or ".press(" in line) and _LOGIN_CLICK_RE.search(line):
            if idx + 1 < len(action_lines):
                return idx + 1
            return 0
    return 0


def _is_business_mutation_statement(stmt: str) -> bool:
    """Distinguish core business mutations from pure page/tab navigation clicks."""
    m = _ACTION_CALL_RE.match(stmt)
    if not m:
        return True
    method = (m.group("method") or "").strip()
    prop = (m.group("prop") or "").strip()
    if method in ("fill", "pressSequentially", "press", "check", "uncheck", "selectOption", "hover", "dragTo", "setInputFiles"):
        return True
    if method in ("click", "dblclick"):
        # Pure navigation links (e.g., productsLink, cartLink, viewCartLink, homeLink, completedLink) stay intact
        if _NAV_ONLY_PROP_RE.search(prop) and not re.search(r"(?:add|delete|remove|toggle|submit|finish|checkout|save|create)", prop, re.I):
            return False
        if _BUSINESS_CLICK_PROP_RE.search(prop):
            return True
    return True


def extract_observed_actions(pom_code: str, spec_code: str) -> list[dict[str, Any]]:
    """Extract ordered observed actions with step index, action type, and semantic target."""
    observed: list[dict[str, Any]] = []
    if pom_code and _POM_EXEC_METHOD_RE.search(pom_code):
        lines = pom_code.splitlines()
        in_exec = False
        cur_method = ""
        brace_depth = 0
        for line_no, line in enumerate(lines, start=1):
            if not in_exec:
                m_exec = _POM_EXEC_METHOD_RE.search(line)
                if m_exec:
                    in_exec = True
                    cur_method = m_exec.group(1)
                    brace_depth = line.count("{") - line.count("}")
                continue
            brace_depth += line.count("{") - line.count("}")
            m_act = _ACTION_CALL_RE.match(line)
            if m_act:
                observed.append({
                    "step_index": len(observed) + 1,
                    "method": cur_method,
                    "line": line_no,
                    "action_type": m_act.group("method"),
                    "semantic_target": m_act.group("prop") or m_act.group("page") or "page",
                    "statement": line.strip(),
                    "is_business_mutation": _is_business_mutation_statement(line),
                })
            if brace_depth <= 0:
                in_exec = False
                cur_method = ""
        if observed:
            return observed

    for line_no, line in enumerate(spec_code.splitlines(), start=1):
        stripped = line.strip()
        m_spec = _SPEC_ACTION_CALL_RE.match(line)
        if (
            m_spec
            and not stripped.startswith("await page.goto(")
            and "addInitScript" not in stripped
            and "clearCookies" not in stripped
        ):
            observed.append({
                "step_index": len(observed) + 1,
                "method": "spec",
                "line": line_no,
                "action_type": m_spec.group("method"),
                "semantic_target": m_spec.group("target").strip(),
                "statement": stripped,
                "is_business_mutation": True,
            })
    return observed


def ablate_workflow_actions(
    pom_code: str,
    spec_code: str,
    *,
    mode: str = "full_workflow",
) -> tuple[str, str, list[str]]:
    """
    Comment out primary state-mutating action steps in `pom_code` (inside
    `executeWorkflow()` / `executeStepN()`) or, if absent, directly in `spec_code`,
    while keeping `page.goto(...)` and any leading login setup intact.

    When `mode == "business_action"`, neutralizes core business mutations while
    keeping pure navigation clicks intact.

    Returns `(ablated_pom_code, ablated_spec_code, ablated_lines)`.
    """
    ablated_lines: list[str] = []

    if pom_code and _POM_EXEC_METHOD_RE.search(pom_code):
        lines = pom_code.splitlines()
        in_exec = False
        brace_depth = 0
        exec_action_indices: list[tuple[int, str]] = []

        for i, line in enumerate(lines):
            if not in_exec and _POM_EXEC_METHOD_RE.search(line):
                in_exec = True
                brace_depth = line.count("{") - line.count("}")
                continue
            if in_exec:
                brace_depth += line.count("{") - line.count("}")
                if _ACTION_CALL_RE.match(line):
                    exec_action_indices.append((i, line))
                if brace_depth <= 0:
                    in_exec = False

        if exec_action_indices:
            prefix_end = _find_login_prefix_end([txt for _, txt in exec_action_indices])
            candidates = exec_action_indices[prefix_end:]
            if mode == "business_action":
                targets = [(idx, orig) for idx, orig in candidates if _is_business_mutation_statement(orig)]
            else:
                targets = candidates
            new_lines = list(lines)
            for idx, orig in targets:
                indent = orig[: len(orig) - len(orig.lstrip())]
                new_lines[idx] = f"{indent}// [ABLATED] {orig.lstrip()}"
                ablated_lines.append(orig.strip())
            return "\n".join(new_lines) + ("\n" if pom_code.endswith("\n") else ""), spec_code, ablated_lines

    # Fallback: ablate action calls directly inside spec_code (preserving page.goto)
    spec_lines = spec_code.splitlines()
    new_spec_lines: list[str] = []
    for line in spec_lines:
        stripped = line.strip()
        if (
            _SPEC_ACTION_CALL_RE.match(line)
            and not stripped.startswith("await page.goto(")
            and "addInitScript" not in stripped
            and "clearCookies" not in stripped
        ):
            if mode == "business_action" and _NAV_ONLY_PROP_RE.search(stripped) and ".click(" in stripped:
                new_spec_lines.append(line)
                continue
            indent = line[: len(line) - len(line.lstrip())]
            new_spec_lines.append(f"{indent}// [ABLATED] {line.lstrip()}")
            ablated_lines.append(stripped)
        else:
            new_spec_lines.append(line)
    return pom_code, "\n".join(new_spec_lines) + ("\n" if spec_code.endswith("\n") else ""), ablated_lines


def extract_destination_url_path(spec_code: str) -> str:
    """Extract an observable destination path from a toHaveURL(...) assertion in spec_code."""
    m_re = _DEST_URL_REGEX_RE.search(spec_code or "")
    if m_re:
        raw = m_re.group(1).replace(r"\/", "/").replace(r"\-", "-").replace(r"\.", ".").strip("^$")
        if raw.startswith("/"):
            return raw
    m_str = _DEST_URL_STR_RE.search(spec_code or "")
    if m_str:
        return m_str.group(1).strip()
    return ""


def build_destination_routed_business_mutant(pom_code: str, spec_code: str, dest_path: str) -> tuple[str, str, list[str]]:
    """In business_action mode, route directly to `dest_path` when a trailing modal-gated nav link was blocked by neutralized business mutations."""
    ablated_pom, ablated_spec, ablated_lines = ablate_workflow_actions(pom_code, spec_code, mode="business_action")
    if not dest_path or not ablated_pom or not _POM_EXEC_METHOD_RE.search(ablated_pom):
        return ablated_pom, ablated_spec, ablated_lines

    lines = ablated_pom.splitlines()
    last_ablated_idx = -1
    for i, ln in enumerate(lines):
        if "// [ABLATED]" in ln:
            last_ablated_idx = i
    if last_ablated_idx < 0:
        return ablated_pom, ablated_spec, ablated_lines

    replaced_nav = False
    for i in range(last_ablated_idx + 1, len(lines)):
        if _ACTION_CALL_RE.match(lines[i]) and not _is_business_mutation_statement(lines[i]):
            indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
            lines[i] = f"{indent}await this.page.goto(new URL({dest_path!r}, this.page.url()).toString()); // [ABLATED_DEST_ROUTE]"
            replaced_nav = True
            break
    if not replaced_nav:
        return ablated_pom, ablated_spec, ablated_lines
    return "\n".join(lines) + ("\n" if pom_code.endswith("\n") else ""), ablated_spec, ablated_lines


def extract_expect_lines(spec_code: str) -> list[str]:
    """Return all verbatim `expect(...)` lines from a Playwright spec."""
    return [line.strip() for line in spec_code.splitlines() if "expect(" in line]


def extract_failed_assertion(output: str) -> str:
    """Extract the failing Playwright assertion or condition from combined test output."""
    if not output:
        return ""
    clean = re.sub(r"\x1b\[[0-9;]*m", "", output)
    m = _ASSERTION_FAIL_RE.search(clean)
    if m:
        return m.group(0).strip()[:240]
    for ln in clean.splitlines():
        s = ln.strip()
        if any(k in s for k in ("Error:", "Expected:", "Received:", "locator.", "strict mode violation")):
            return s[:240]
    return ""


def _execute_single_ablation(
    spec_path: Path,
    pom_path: Path | None,
    ablated_pom: str,
    ablated_spec: str,
    ablated_lines: list[str],
    expect_lines: list[str],
    mode: str,
    env_extra: dict[str, str] | None,
    timeout_seconds: int,
) -> dict[str, Any]:
    repo_root = Path(__file__).resolve().parents[1]
    stage_root = repo_root / "qa-artifacts" / f".ablation_stage_{uuid.uuid4().hex[:10]}"
    stage_root.mkdir(parents=True, exist_ok=True)
    try:
        if spec_path.parent.name == "tests":
            output_src = spec_path.parent.parent
            output_dst = stage_root / "output"
            shutil.copytree(
                output_src,
                output_dst,
                ignore=shutil.ignore_patterns("test-results", "logs", "*.webm", "*.zip", "*.png"),
            )
            staged_spec = output_dst / "tests" / spec_path.name
            staged_spec.write_text(ablated_spec, encoding="utf-8")
            if pom_path and pom_path.parent.name == "pages":
                staged_pom = output_dst / "pages" / pom_path.name
                staged_pom.write_text(ablated_pom, encoding="utf-8")
        else:
            staged_spec = stage_root / spec_path.name
            staged_spec.write_text(ablated_spec, encoding="utf-8")
            if pom_path:
                staged_pom = stage_root / pom_path.name
                staged_pom.write_text(ablated_pom, encoding="utf-8")

        cfg_file = stage_root / "playwright.ablation.config.mjs"
        test_dir_rel = "output/tests" if spec_path.parent.name == "tests" else "."
        abl_test_timeout_ms = compute_ablation_test_timeout_ms(ablated_spec)
        cfg_file.write_text(
            f"import {{ defineConfig }} from '@playwright/test';\n"
            f"export default defineConfig({{\n"
            f"  testDir: {test_dir_rel!r},\n"
            f"  timeout: {abl_test_timeout_ms},\n"
            f"  use: {{ headless: true }},\n"
            f"}});\n",
            encoding="utf-8",
        )

        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        env.setdefault("NODE_PATH", str(repo_root / "node_modules"))

        npx_bin = "npx.cmd" if sys.platform == "win32" else "npx"
        cmd = [
            npx_bin,
            "playwright",
            "test",
            staged_spec.name,
            f"--config={cfg_file}",
            "--reporter=line",
            "--retries=0",
        ]
        effective_subproc_timeout = max(timeout_seconds, int(abl_test_timeout_ms / 1000) + 30)
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=effective_subproc_timeout,
        )
        combined_output = (proc.stdout + "\n" + proc.stderr).strip()
        ablated_passed = proc.returncode == 0
        infra_error = (not ablated_passed) and bool(_INFRA_ERROR_RE.search(combined_output))
        crash_error = (not ablated_passed) and bool(_COMPILE_OR_RUNTIME_CRASH_RE.search(combined_output))
        verdict, coupled_timeout = classify_ablation_outcome(proc.returncode, combined_output)
        failed_cond = "" if ablated_passed else extract_failed_assertion(combined_output)
        workflow_failure = verdict == "KILLED"

        if infra_error or crash_error or coupled_timeout:
            err_label = (
                "ERROR (COUPLED_ACTION_TIMEOUT)"
                if coupled_timeout
                else ("ERROR (COMPILE_OR_RUNTIME_CRASH)" if crash_error else "ERROR (INFRA_FAILURE)")
            )
            return {
                "verdict": "ERROR",
                "ablation_mode": mode,
                "normal_run": "PASS",
                "ablated_run": err_label,
                "ablated_lines": ablated_lines,
                "expect_lines": expect_lines,
                "failed_assertion_or_condition": failed_cond or combined_output[-240:],
                "workflow_related_failure": False,
                "infra_error_excluded": True,
                "coupled_action_timeout": coupled_timeout,
                "returncode": proc.returncode,
                "output": f"{err_label} during ablated run: {combined_output[-1000:]}",
            }
        return {
            "verdict": verdict,
            "ablation_mode": mode,
            "normal_run": "PASS",
            "ablated_run": "PASS" if ablated_passed else "FAIL",
            "ablated_lines": ablated_lines,
            "expect_lines": expect_lines,
            "failed_assertion_or_condition": failed_cond,
            "workflow_related_failure": workflow_failure,
            "infra_error_excluded": False,
            "coupled_action_timeout": False,
            "returncode": proc.returncode,
            "output": combined_output[-1000:],
        }
    except subprocess.TimeoutExpired:
        return {
            "verdict": "ERROR",
            "ablation_mode": mode,
            "normal_run": "PASS",
            "ablated_run": "ERROR (TIMEOUT)",
            "ablated_lines": ablated_lines,
            "expect_lines": expect_lines,
            "failed_assertion_or_condition": f"Timeout after {timeout_seconds}s",
            "workflow_related_failure": False,
            "infra_error_excluded": True,
            "returncode": 124,
            "output": f"Ablated run timed out after {timeout_seconds}s.",
        }
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def ablate_test_plan_ir(
    plan: Any,
    *,
    mode: str = "full_workflow",
    dest_path: str = "",
) -> tuple[Any, list[str]]:
    """
    IR-level ablation (v1.2 Step 2): mark target ActionStepIR entries `ablated=True`
    without deleting steps or altering PomMethodIR parameter signatures.
    """
    from schemas.test_plan_ir import ActionKind, ActionRole, ActionStepIR

    mutated = plan.model_copy(deep=True)
    ablated_descriptions: list[str] = []
    last_ablated_pos: tuple[int, int] | None = None

    for m_idx, method in enumerate(mutated.methods):
        for s_idx, step in enumerate(method.steps):
            role = step.action_role
            if role in (ActionRole.LOGIN_SETUP, ActionRole.SCAFFOLDING):
                continue
            should_ablate = (
                role in (ActionRole.BUSINESS_MUTATION, ActionRole.NAVIGATION)
                if mode == "full_workflow"
                else role == ActionRole.BUSINESS_MUTATION
            )
            if should_ablate:
                step.ablated = True
                last_ablated_pos = (m_idx, s_idx)
                ablated_descriptions.append(
                    f"{method.method_name}: {step.kind.value}({step.target_property or 'page'})"
                )

    if mode == "business_action" and dest_path and last_ablated_pos is not None:
        replaced = False
        for m_idx, method in enumerate(mutated.methods):
            for s_idx, step in enumerate(method.steps):
                if (m_idx, s_idx) <= last_ablated_pos:
                    continue
                if step.action_role == ActionRole.NAVIGATION and not step.ablated:
                    method.steps[s_idx] = ActionStepIR(
                        kind=ActionKind.NAVIGATE_TO_DEST,
                        target_property="",
                        route_url=dest_path,
                        action_role=ActionRole.NAVIGATION,
                        ablated=False,
                    )
                    replaced = True
                    break
            if replaced:
                break

    return mutated, ablated_descriptions


def _emit_ablated_pom_from_ir(plan: Any) -> str:
    """Re-emit Page Object TypeScript deterministically from an ablated TestPlanIR."""
    from utils.ir_compiler import emit_test_plan_to_files

    with tempfile.TemporaryDirectory() as td:
        tmp_pom = Path(td) / "ablatedPage.ts"
        tmp_spec = Path(td) / "ablated.spec.ts"
        emit_test_plan_to_files(plan, str(tmp_pom), str(tmp_spec))
        return tmp_pom.read_text(encoding="utf-8")


def run_action_ablation(
    spec_path: Path,
    pom_path: Path | None = None,
    normal_passed: bool = True,
    env_extra: dict[str, str] | None = None,
    timeout_seconds: int = 45,
    *,
    run_selective_business: bool = True,
    ir_path: Path | None = None,
) -> dict[str, Any]:
    """
    Run Playwright on ablated temporary copies of `spec_path` (and `pom_path`)
    and produce an inspectable action-level ablation report.
    Uses IR-level ablation (`ablation_engine="ir"`) whenever `test_plan_ir.json`
    is available, falling back to regex ablation (`"regex_fallback"`) otherwise.
    """
    spec_path = Path(spec_path).resolve()
    spec_code = spec_path.read_text(encoding="utf-8")
    expect_lines = extract_expect_lines(spec_code)
    pom_code = ""
    if pom_path and Path(pom_path).exists():
        pom_path = Path(pom_path).resolve()
        pom_code = pom_path.read_text(encoding="utf-8")
    observed_actions = extract_observed_actions(pom_code, spec_code)

    # Resolve TestPlanIR artifact if provided or present alongside output/ir/<slug>.test_plan_ir.json
    resolved_ir_path = Path(ir_path).resolve() if ir_path and Path(ir_path).exists() else None
    if resolved_ir_path is None and spec_path.parent.name == "tests":
        cand_ir = spec_path.parent.parent / "ir" / f"{spec_path.name.removesuffix('.spec.ts')}.test_plan_ir.json"
        if cand_ir.exists():
            resolved_ir_path = cand_ir.resolve()

    loaded_plan = None
    ablation_engine = "regex_fallback"
    if resolved_ir_path is not None:
        try:
            from schemas.test_plan_ir import TestPlanIR

            loaded_plan = TestPlanIR.model_validate_json(resolved_ir_path.read_text(encoding="utf-8"))
            ablation_engine = "ir"
        except Exception:
            loaded_plan = None
            ablation_engine = "regex_fallback"

    if not normal_passed:
        return {
            "verdict": "SKIPPED",
            "ablation_mode": "full_workflow",
            "ablation_engine": ablation_engine,
            "normal_run": "FAIL",
            "ablated_run": "SKIPPED",
            "observed_actions": observed_actions,
            "selected_for_ablation": [],
            "neutralized_actions": [],
            "ablated_lines": [],
            "expect_lines": expect_lines,
            "failed_assertion_or_condition": "",
            "workflow_related_failure": False,
            "infra_error_excluded": False,
            "modes": {},
            "returncode": None,
            "output": "Normal run did not pass; ablation skipped.",
        }

    if loaded_plan is not None:
        try:
            full_plan, full_lines = ablate_test_plan_ir(loaded_plan, mode="full_workflow")
            full_pom = _emit_ablated_pom_from_ir(full_plan) if full_lines else pom_code
            full_spec = spec_code
        except Exception as emit_err:
            return {
                "verdict": "ERROR",
                "ablation_mode": "full_workflow",
                "ablation_engine": "ir",
                "normal_run": "PASS",
                "ablated_run": "ERROR (IR_EMIT_FAILURE)",
                "observed_actions": observed_actions,
                "selected_for_ablation": [],
                "neutralized_actions": [],
                "ablated_lines": [],
                "expect_lines": expect_lines,
                "failed_assertion_or_condition": str(emit_err)[:240],
                "workflow_related_failure": False,
                "infra_error_excluded": True,
                "modes": {},
                "returncode": 1,
                "output": f"IR ablation emission failed: {emit_err}",
            }
    else:
        full_pom, full_spec, full_lines = ablate_workflow_actions(pom_code, spec_code, mode="full_workflow")

    if not full_lines:
        return {
            "verdict": "SURVIVED",
            "ablation_mode": "full_workflow",
            "ablation_engine": ablation_engine,
            "normal_run": "PASS",
            "ablated_run": "PASS (NO_ACTIONS_TO_ABLATE)",
            "observed_actions": observed_actions,
            "selected_for_ablation": [],
            "neutralized_actions": [],
            "ablated_lines": [],
            "expect_lines": expect_lines,
            "failed_assertion_or_condition": "",
            "workflow_related_failure": False,
            "infra_error_excluded": False,
            "modes": {},
            "returncode": 0,
            "output": "No state-mutating action lines found to ablate.",
        }

    full_res = _execute_single_ablation(
        spec_path, pom_path, full_pom, full_spec, full_lines, expect_lines, "full_workflow", env_extra, timeout_seconds
    )
    modes: dict[str, Any] = {"full_workflow": full_res}
    primary_res = full_res

    if run_selective_business and full_res["verdict"] == "KILLED":
        if loaded_plan is not None:
            biz_plan, biz_lines = ablate_test_plan_ir(loaded_plan, mode="business_action")
            biz_pom = _emit_ablated_pom_from_ir(biz_plan) if (biz_lines and len(biz_lines) < len(full_lines)) else ""
            biz_spec = spec_code
        else:
            biz_pom, biz_spec, biz_lines = ablate_workflow_actions(pom_code, spec_code, mode="business_action")

        if biz_lines and len(biz_lines) < len(full_lines):
            biz_res = _execute_single_ablation(
                spec_path, pom_path, biz_pom, biz_spec, biz_lines, expect_lines, "business_action", env_extra, timeout_seconds
            )
            if biz_res.get("coupled_action_timeout"):
                dest_path = extract_destination_url_path(spec_code)
                if dest_path:
                    if loaded_plan is not None:
                        routed_plan, routed_lines = ablate_test_plan_ir(loaded_plan, mode="business_action", dest_path=dest_path)
                        routed_pom = _emit_ablated_pom_from_ir(routed_plan)
                        routed_spec = spec_code
                    else:
                        routed_pom, routed_spec, routed_lines = build_destination_routed_business_mutant(pom_code, spec_code, dest_path)
                    if routed_pom != biz_pom:
                        biz_res = _execute_single_ablation(
                            spec_path, pom_path, routed_pom, routed_spec, routed_lines, expect_lines, "business_action", env_extra, timeout_seconds
                        )
            modes["business_action"] = biz_res
            if biz_res["verdict"] in ("SURVIVED", "ERROR"):
                primary_res = biz_res

    return {
        "verdict": primary_res["verdict"],
        "ablation_mode": primary_res["ablation_mode"],
        "ablation_engine": ablation_engine,
        "normal_run": primary_res["normal_run"],
        "ablated_run": primary_res["ablated_run"],
        "observed_actions": observed_actions,
        "selected_for_ablation": primary_res["ablated_lines"],
        "neutralized_actions": primary_res["ablated_lines"],
        "ablated_lines": primary_res["ablated_lines"],
        "expect_lines": expect_lines,
        "failed_assertion_or_condition": primary_res["failed_assertion_or_condition"],
        "workflow_related_failure": primary_res["workflow_related_failure"],
        "infra_error_excluded": primary_res["infra_error_excluded"],
        "modes": modes,
        "returncode": primary_res["returncode"],
        "output": primary_res["output"],
    }
