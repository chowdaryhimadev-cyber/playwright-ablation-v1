"""Bridge to standalone `playwright-ablation-gate` CLI (ts-morph AST + AsyncLocalStorage runtime gate)."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import structlog

log = structlog.get_logger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text or "")


def resolve_standalone_gate_cli() -> Optional[Path]:
    """Locate the standalone `playwright-ablation-gate` built CLI (`dist/cli.js`) portably.

    Resolution order (zero hardcoded drive letters):
      1. `PLAYWRIGHT_ABLATION_GATE_CLI` environment variable (explicit override)
      2. Relative sibling repository `../playwright-ablation-gate/dist/cli.js` (or two levels up)
      3. Returns `None` so callers cleanly fall back to `npx --yes playwright-ablation-gate`
    """
    env_override = (os.getenv("PLAYWRIGHT_ABLATION_GATE_CLI") or "").strip()
    if env_override:
        p = Path(env_override)
        if p.exists():
            log.info("standalone_ablation_gate_cli_resolved", path=str(p.resolve()))
            return p.resolve()
    candidates = [
        REPO_ROOT.parent / "playwright-ablation-gate" / "dist" / "cli.js",
        REPO_ROOT.parent.parent / "playwright-ablation-gate" / "dist" / "cli.js",
    ]
    for cand in candidates:
        if cand.exists():
            resolved = cand.resolve()
            log.info("standalone_ablation_gate_cli_resolved", path=str(resolved))
            return resolved
    return None


def build_standalone_gate_command(
    spec_path: Path,
    *,
    ast_only: bool = False,
    per_action: bool = True,
    max_mutations: Optional[int] = None,
    baseline_retries: Optional[int] = None,
    project: Optional[str] = None,
    reset_state_cmd: Optional[str] = None,
) -> tuple[list[str], Optional[Path]]:
    """Build the portable Gate CLI invocation (`node <cli.js>` or `npx --yes playwright-ablation-gate`)."""
    cli_js = resolve_standalone_gate_cli()
    resolved_spec = Path(spec_path).resolve()
    if cli_js is not None:
        cmd: list[str] = ["node", str(cli_js), str(resolved_spec), "--json"]
    else:
        npx_bin = "npx.cmd" if os.name == "nt" else "npx"
        cmd = [npx_bin, "--yes", "playwright-ablation-gate", str(resolved_spec), "--json"]
    if ast_only:
        cmd.append("--ast-only")
    elif per_action:
        cmd.append("--per-action")
        eff_max = max(1, int(max_mutations)) if max_mutations is not None else 8
        cmd.extend(["--max-mutations", str(eff_max)])
    if not ast_only and baseline_retries is not None:
        cmd.extend(["--baseline-retries", str(max(0, int(baseline_retries)))])
    if not ast_only and project and str(project).strip():
        cmd.extend(["--project", str(project).strip()])
    if not ast_only and reset_state_cmd and str(reset_state_cmd).strip():
        cmd.extend(["--reset-state-cmd", str(reset_state_cmd).strip()])
    return cmd, cli_js


def _extract_json_from_cli_output(stdout: str) -> Optional[dict[str, Any]]:
    raw = (stdout or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    idx = raw.find("{")
    ridx = raw.rfind("}")
    if idx >= 0 and ridx > idx:
        try:
            parsed = json.loads(raw[idx : ridx + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None


def _discover_spec_run_metadata(resolved_spec: Path) -> tuple[str, str]:
    """Auto-discover `(origin_base_url, storage_state_path)` for specs generated under `<run_dir>/output/tests/*.spec.ts`."""
    discovered_origin = ""
    discovered_storage = ""
    try:
        if resolved_spec.is_file() and resolved_spec.parent.name == "tests":
            run_dir = resolved_spec.parent.parent.parent
            trace_file = run_dir / "v4_trace.json"
            if trace_file.is_file():
                tdata = json.loads(trace_file.read_text(encoding="utf-8"))
                s_url = str(tdata.get("start_url") or "").strip()
                if s_url:
                    ps = urlsplit(s_url)
                    if ps.scheme and ps.netloc:
                        discovered_origin = f"{ps.scheme}://{ps.netloc}"
            verdict_file = run_dir / "v4_verdict.json"
            if verdict_file.is_file():
                vdata = json.loads(verdict_file.read_text(encoding="utf-8"))
                sp = str(vdata.get("loaded_storage_state_path") or "").strip()
                if sp and Path(sp).is_file():
                    discovered_storage = str(Path(sp).resolve())
        if not discovered_storage and resolved_spec.is_file():
            spec_txt = resolved_spec.read_text(encoding="utf-8", errors="replace")
            m = re.search(
                r"test\.use\(\s*\{\s*storageState\s*:\s*(?:process\.env\.[A-Z0-9_]+\s*\|\|\s*)?['\"]([^'\"]+)['\"]",
                spec_txt,
            )
            if m:
                cand = Path(m.group(1))
                if not cand.is_absolute():
                    cand = (REPO_ROOT / cand).resolve()
                if cand.is_file():
                    discovered_storage = str(cand)
    except Exception:
        pass
    return discovered_origin, discovered_storage


def run_standalone_ablation_gate(
    spec_path: Path,
    *,
    ast_only: bool = False,
    per_action: bool = True,
    max_mutations: Optional[int] = None,
    baseline_retries: Optional[int] = None,
    project: Optional[str] = None,
    reset_state_cmd: Optional[str] = None,
    timeout_seconds: int = 240,
    env_extra: Optional[dict[str, str]] = None,
    cwd: Optional[Path] = None,
    base_url: Optional[str] = None,
    use_auth: Optional[bool] = None,
    storage_state_path: Optional[Path | str] = None,
    extra_http_headers: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Run the standalone `playwright-ablation-gate` CLI with `--json` (and `--per-action`)
    and map its verdict cleanly into `playwright-ablation-v1`'s ablation report schema."""
    resolved_spec = Path(spec_path).resolve()
    env = os.environ.copy()
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items() if v is not None})

    eff_reset = (reset_state_cmd or env.get("QA_RESET_STATE_CMD") or "").strip()
    if eff_reset:
        env["QA_RESET_STATE_CMD"] = eff_reset

    cmd, cli_js = build_standalone_gate_command(
        resolved_spec,
        ast_only=ast_only,
        per_action=per_action,
        max_mutations=max_mutations,
        baseline_retries=baseline_retries,
        project=project,
        reset_state_cmd=eff_reset or None,
    )

    discovered_origin, discovered_storage = _discover_spec_run_metadata(resolved_spec)

    # Forward target base URL cleanly
    eff_base_url = (
        base_url
        or env.get("PLAYWRIGHT_BASE_URL")
        or env.get("BASE_URL")
        or discovered_origin
        or ""
    ).strip()
    if eff_base_url:
        env["PLAYWRIGHT_BASE_URL"] = eff_base_url
        env["BASE_URL"] = eff_base_url

    # Auto-infer QA_WORKSPACE_OUTPUT for specs living under <workspace>/output/tests/*.spec.ts
    if not env.get("QA_WORKSPACE_OUTPUT") and resolved_spec.is_file() and resolved_spec.parent.name == "tests":
        env["QA_WORKSPACE_OUTPUT"] = str(resolved_spec.parent.parent)

    # Forward explicit auth/no-auth env vars expected by playwright.config.ts (`NO_AUTH !== '1' && USE_AUTH !== '0'`)
    eff_storage = (str(storage_state_path).strip() if storage_state_path else "") or discovered_storage
    if eff_storage:
        env["PW_STORAGE_STATE"] = eff_storage
        env["QA_STORAGE_STATE"] = eff_storage
        env["PLAYWRIGHT_STORAGE_STATE"] = eff_storage
        env["NO_AUTH"] = "0"
        env["USE_AUTH"] = "1"
    elif use_auth is False or (
        use_auth is None
        and not env.get("PW_STORAGE_STATE")
        and not env.get("QA_STORAGE_STATE")
        and not env.get("PLAYWRIGHT_STORAGE_STATE")
        and not env.get("AUTH_STATE_PATH")
        and env.get("USE_AUTH") not in ("1", "true", "True")
    ):
        env["NO_AUTH"] = "1"
        env["USE_AUTH"] = "0"

    if extra_http_headers:
        try:
            env["EXTRA_HTTP_HEADERS"] = json.dumps(extra_http_headers)
        except Exception:
            pass

    gate_root = cli_js.parent.parent.resolve() if cli_js is not None else None
    if cwd is not None:
        run_cwd = str(Path(cwd).resolve())
    elif gate_root is not None and str(resolved_spec).lower().startswith(str(gate_root).lower()):
        run_cwd = str(gate_root)
    else:
        run_cwd = str(REPO_ROOT.resolve())
    try:
        proc = subprocess.run(
            cmd,
            cwd=run_cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "verdict": "INFRA_ERROR",
            "error_type": "TIMEOUT",
            "ablation_engine": "standalone_ablation_gate",
            "ablation_mode": "standalone_runtime",
            "error": f"playwright-ablation-gate timed out after {timeout_seconds}s: {exc}",
            "pre_hardening_score": 0.0,
            "post_hardening_score": 0.0,
            "mutations": [],
            "survived_mutations": [],
        }

    parsed = _extract_json_from_cli_output(proc.stdout)
    if not parsed:
        return {
            "verdict": "INFRA_ERROR",
            "error_type": "INVALID_JSON_OUTPUT",
            "ablation_engine": "standalone_ablation_gate",
            "ablation_mode": "standalone_runtime",
            "returncode": proc.returncode,
            "error": f"Failed to parse JSON output from playwright-ablation-gate: {(proc.stderr or proc.stdout)[:300]}",
            "pre_hardening_score": 0.0,
            "post_hardening_score": 0.0,
            "mutations": [],
            "survived_mutations": [],
        }

    return map_standalone_gate_report(parsed, returncode=proc.returncode, ast_only=ast_only, spec_name=resolved_spec.name)


def map_standalone_gate_report(
    parsed: dict[str, Any],
    *,
    returncode: int = 0,
    ast_only: bool = False,
    spec_name: str = "",
) -> dict[str, Any]:
    """Deterministically map `playwright-ablation-gate --json` output into v1's ablation schema.
    Infrastructure/auth/config crashes (`ablation.verdict == 'ERROR'`) ALWAYS map to `INFRA_ERROR`,
    never to `SURVIVED`."""
    passed = bool(parsed.get("passed")) and returncode == 0
    files = parsed.get("files") if isinstance(parsed.get("files"), list) else []

    ast_violations: list[Any] = list(parsed.get("astViolations") or parsed.get("ast_violations") or [])
    infra_errors: list[str] = []
    error_type: Optional[str] = None
    killed_count = 0
    survived_count = 0
    infra_count = 0
    total_actions_recorded = 0
    mutants_run = 0
    per_action_mutants: list[dict[str, Any]] = []
    survived_mutants_list: list[dict[str, Any]] = []

    for f_entry in files:
        if not isinstance(f_entry, dict):
            continue
        f_ast = f_entry.get("ast") if isinstance(f_entry.get("ast"), dict) else {}
        if isinstance(f_ast.get("violations"), list) and f_ast["violations"]:
            ast_violations.extend(f_ast["violations"])
        f_ab = f_entry.get("ablation") if isinstance(f_entry.get("ablation"), dict) else {}
        ab_verdict = str(f_ab.get("verdict") or "").strip().upper()
        ab_out = _strip_ansi(str(f_ab.get("output") or ""))
        f_tests = f_ab.get("tests") if isinstance(f_ab.get("tests"), list) else []
        first_test_err = next(
            (
                _strip_ansi(str(t.get("error") or "")).strip()
                for t in f_tests
                if isinstance(t, dict) and str(t.get("error") or "").strip()
            ),
            "",
        )
        if isinstance(f_ab.get("mutants"), list):
            # Per-action indexed ablation metrics
            total_actions_recorded += int(f_ab.get("totalActionsRecorded") or 0)
            mutants_run += int(f_ab.get("mutantsRun") or len(f_ab["mutants"]))
            killed_count += int(f_ab.get("killed") or 0)
            survived_count += int(f_ab.get("survived") or 0)
            infra_count += int(f_ab.get("infraErrors") or 0)
            for m in f_ab["mutants"]:
                if isinstance(m, dict):
                    per_action_mutants.append(m)
                    if str(m.get("verdict") or "").upper() == "SURVIVED":
                        survived_mutants_list.append(m)
                    elif str(m.get("verdict") or "").upper() == "INFRA_ERROR":
                        infra_errors.append(_strip_ansi(str(m.get("error") or "INFRA_ERROR"))[:300])
            if ab_verdict in ("ERROR", "BASELINE_FAILED") and not error_type:
                error_type = "AUTH_CONFIG_ERROR" if ("authagent" in ab_out.lower() or "test_email" in ab_out.lower()) else ab_verdict
            if ab_verdict == "BASELINE_FAILED":
                infra_count = max(infra_count, 1)
                detail = first_test_err or ab_out or "Baseline run failed"
                infra_errors.append(f"BASELINE_FAILED: {detail}"[:400])
        elif ab_verdict in ("ERROR", "BASELINE_FAILED") or (
            ab_verdict not in ("KILLED", "PASS", "PASSED", "SURVIVED", "FAKE_GREEN", "")
            and "infrastructure" in ab_out.lower()
        ):
            infra_count += 1
            detail = first_test_err or ab_out or f"ablation.verdict={ab_verdict}"
            prefixed = f"{ab_verdict}: {detail}" if ab_verdict == "BASELINE_FAILED" and not detail.upper().startswith("BASELINE_FAILED") else detail
            infra_errors.append(prefixed[:400])
            if "authagent" in ab_out.lower() or "test_email" in ab_out.lower():
                error_type = "AUTH_CONFIG_ERROR"
            elif not error_type:
                error_type = "BASELINE_FAILED" if ab_verdict == "BASELINE_FAILED" else "INFRA_ERROR"
        elif ab_verdict in ("KILLED", "PASS", "PASSED"):
            killed_count += 1
        elif ab_verdict in ("SURVIVED", "FAKE_GREEN"):
            survived_count += 1

    ablation_info = parsed.get("ablation") if isinstance(parsed.get("ablation"), dict) else {}
    top_ab_verdict = str(ablation_info.get("verdict") or ablation_info.get("status") or "").strip().upper()
    if top_ab_verdict == "ERROR":
        infra_count += 1
        out_txt = str(ablation_info.get("output") or "")
        infra_errors.append(out_txt[:400] or "ablation.verdict=ERROR")
        if "authagent" in out_txt.lower() or "test_email" in out_txt.lower():
            error_type = "AUTH_CONFIG_ERROR"
        elif not error_type:
            error_type = "INFRA_ERROR"

    raw_status = str(ablation_info.get("status") or parsed.get("status") or ("PASS" if passed else "FAIL")).upper()
    denom = killed_count + survived_count
    computed_score = round(killed_count / denom, 4) if denom > 0 else (1.0 if passed else 0.0)

    if passed:
        verdict = "KILLED"
        score = computed_score if denom > 0 else 1.0
    elif infra_count > 0 and not ast_violations and survived_count == 0:
        verdict = "INFRA_ERROR"
        score = 0.0
    elif ast_violations or survived_count > 0 or raw_status in ("SURVIVED", "FAKE_GREEN"):
        verdict = "SURVIVED"
        score = computed_score if not ast_violations else 0.0
    else:
        verdict = "INFRA_ERROR"
        error_type = error_type or "INFRA_ERROR"
        score = 0.0

    log.info(
        "standalone_ablation_gate_done",
        spec=spec_name,
        passed=passed,
        verdict=verdict,
        error_type=error_type,
        returncode=returncode,
        ast_violations=len(ast_violations),
        killed=killed_count,
        survived=survived_count,
        infra=infra_count,
        mutants_run=mutants_run,
        score=score,
    )
    return {
        "verdict": verdict,
        **({"error_type": error_type} if error_type else {}),
        **({"error": _strip_ansi("; ".join(infra_errors))[:500]} if infra_errors else {}),
        "ablation_engine": "standalone_ablation_gate",
        "ablation_mode": "ast_only" if ast_only else ("standalone_per_action" if per_action_mutants else "standalone_runtime"),
        "returncode": returncode,
        "ast_passed": len(ast_violations) == 0,
        "ast_violations": ast_violations,
        "total_actions_recorded": total_actions_recorded,
        "mutants_run": mutants_run,
        "killed_count": killed_count,
        "survived_count": survived_count,
        "infra_count": infra_count,
        "infra_error_count": infra_count,
        "pre_hardening_score": score,
        "post_hardening_score": score,
        "mutations": per_action_mutants,
        "survived_mutations": (
            []
            if (passed or verdict == "INFRA_ERROR")
            else (survived_mutants_list or [{"reason": raw_status, "ast_violations": ast_violations}])
        ),
        "raw_gate_report": parsed,
    }
