"""Bridge to standalone `playwright-ablation-gate` CLI (ts-morph AST + AsyncLocalStorage runtime gate)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Optional

import structlog

log = structlog.get_logger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]


def resolve_standalone_gate_cli() -> Optional[Path]:
    """Locate the standalone `playwright-ablation-gate` built CLI (`dist/cli.js`)."""
    env_override = (os.getenv("PLAYWRIGHT_ABLATION_GATE_CLI") or "").strip()
    if env_override:
        p = Path(env_override)
        if p.exists():
            return p
    candidates = [
        REPO_ROOT.parent / "playwright-ablation-gate" / "dist" / "cli.js",
        REPO_ROOT.parent.parent / "playwright-ablation-gate" / "dist" / "cli.js",
        Path(r"D:\Downloads\playwright-ablation-gate\dist\cli.js"),
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return None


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


def run_standalone_ablation_gate(
    spec_path: Path,
    *,
    ast_only: bool = False,
    timeout_seconds: int = 120,
    env_extra: Optional[dict[str, str]] = None,
    cwd: Optional[Path] = None,
) -> dict[str, Any]:
    """Run the standalone `playwright-ablation-gate` CLI with `--json` and map its verdict
    cleanly into `playwright-ablation-v1`'s ablation report schema."""
    cli_js = resolve_standalone_gate_cli()
    if cli_js is None:
        return {
            "verdict": "INFRA_ERROR",
            "ablation_engine": "standalone_ablation_gate",
            "ablation_mode": "standalone_runtime",
            "error": "Standalone playwright-ablation-gate CLI (dist/cli.js) not found",
            "pre_hardening_score": 0.0,
            "post_hardening_score": 0.0,
            "mutations": [],
            "survived_mutations": [],
        }

    cmd = ["node", str(cli_js), str(spec_path.resolve()), "--json"]
    if ast_only:
        cmd.append("--ast-only")

    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)

    run_cwd = str((cwd or cli_js.parent.parent).resolve())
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
            "ablation_engine": "standalone_ablation_gate",
            "ablation_mode": "standalone_runtime",
            "returncode": proc.returncode,
            "error": f"Failed to parse JSON output from playwright-ablation-gate: {(proc.stderr or proc.stdout)[:300]}",
            "pre_hardening_score": 0.0,
            "post_hardening_score": 0.0,
            "mutations": [],
            "survived_mutations": [],
        }

    passed = bool(parsed.get("passed")) and proc.returncode == 0
    ast_violations = parsed.get("astViolations") or parsed.get("ast_violations") or []
    ablation_info = parsed.get("ablation") if isinstance(parsed.get("ablation"), dict) else {}
    raw_status = str(ablation_info.get("status") or parsed.get("status") or ("PASS" if passed else "FAIL")).upper()

    if passed:
        verdict = "KILLED"
        score = 1.0
    elif ast_violations or raw_status in ("SURVIVED", "FAKE_GREEN", "FAIL", "FAILED"):
        verdict = "SURVIVED"
        score = 0.0
    else:
        verdict = "INFRA_ERROR"
        score = 0.0

    log.info(
        "standalone_ablation_gate_done",
        spec=spec_path.name,
        passed=passed,
        verdict=verdict,
        returncode=proc.returncode,
        ast_violations=len(ast_violations),
    )
    return {
        "verdict": verdict,
        "ablation_engine": "standalone_ablation_gate",
        "ablation_mode": "ast_only" if ast_only else "standalone_runtime",
        "returncode": proc.returncode,
        "ast_passed": len(ast_violations) == 0,
        "ast_violations": ast_violations,
        "pre_hardening_score": score,
        "post_hardening_score": score,
        "mutations": [],
        "survived_mutations": [] if passed else [{"reason": raw_status, "ast_violations": ast_violations}],
        "raw_gate_report": parsed,
    }
