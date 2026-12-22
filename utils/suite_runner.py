"""Bounded parallel multi-goal suite runner with isolated output directories and merged SARIF 2.1.0."""
from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]


def load_suite_manifest(manifest_path: str | Path) -> dict[str, Any]:
    """Load and validate a suite manifest JSON file."""
    p = Path(manifest_path)
    if not p.exists() or not p.is_file():
        raise ValueError(f"Suite manifest does not exist: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Suite manifest is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Suite manifest root must be a JSON object")
    targets = data.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ValueError("Suite manifest must define a non-empty 'targets' array")
    seen_ids: set[str] = set()
    for idx, t in enumerate(targets):
        if not isinstance(t, dict):
            raise ValueError(f"Target at index {idx} must be a JSON object")
        tid = str(t.get("id") or "").strip()
        url = str(t.get("url") or "").strip()
        goal = str(t.get("goal") or "").strip()
        if not tid or not url or not goal:
            raise ValueError(f"Target at index {idx} must include non-empty 'id', 'url', and 'goal'")
        if tid in seen_ids:
            raise ValueError(f"Duplicate target id in suite manifest: {tid}")
        seen_ids.add(tid)
    return data


def merge_sarif_documents(sarif_paths: list[tuple[str, Path]]) -> dict[str, Any]:
    """Merge per-target SARIF 2.1.0 files into one schema-valid SARIF 2.1.0 document."""
    rules_by_id: dict[str, dict[str, Any]] = {}
    merged_results: list[dict[str, Any]] = []

    for target_id, sp in sarif_paths:
        if not sp.exists():
            continue
        try:
            doc = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            continue
        for run in doc.get("runs") or []:
            driver = (run.get("tool") or {}).get("driver") or {}
            for rule in driver.get("rules") or []:
                rid = str(rule.get("id") or "")
                if rid and rid not in rules_by_id:
                    rules_by_id[rid] = rule
            for res in run.get("results") or []:
                item = dict(res)
                msg = dict(item.get("message") or {})
                txt = str(msg.get("text") or "")
                if txt and not txt.startswith(f"[{target_id}]"):
                    msg["text"] = f"[{target_id}] {txt}"
                item["message"] = msg
                merged_results.append(item)

    return {
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "playwright-ablation-gate",
                        "rules": list(rules_by_id.values()),
                    }
                },
                "results": merged_results,
            }
        ],
    }


def render_suite_markdown(summary: dict[str, Any]) -> str:
    """Render a compact Markdown summary table for a multi-goal suite run."""
    lines = [
        f"## Playwright Ablation Suite Summary — **{summary.get('status', 'FAIL')}**",
        "",
        f"- **Suite Run ID:** `{summary.get('suite_run_id')}`",
        f"- **Workers:** `{summary.get('workers')}`",
        f"- **Passed / Total:** `{summary.get('passed_count')} / {summary.get('total_targets')}`",
        "",
        "| Target ID | URL | Exit | Score | KILLED_D / KILLED_C | SURVIVED | Runtime Bugs | Duration |",
        "| --- | --- | ---: | ---: | :---: | ---: | ---: | ---: |",
    ]
    for r in summary.get("targets") or []:
        sc = r.get("mutation_score")
        sc_str = f"{sc:.2%}" if isinstance(sc, (int, float)) else "N/A"
        lines.append(
            f"| `{r.get('id')}` | {r.get('url')} | `{r.get('exit_code')}` | `{sc_str}` | "
            f"`{r.get('killed_direct', 0)} / {r.get('killed_coupled', 0)}` | `{r.get('survived', 0)}` | "
            f"`{r.get('runtime_bugs', 0)}` | `{r.get('duration_s', 0)}s` |"
        )
    return "\n".join(lines) + "\n"


def _default_execute_target(
    target: dict[str, Any],
    target_out_dir: Path,
    *,
    extra_cli_args: list[str],
    timeout_s: int,
) -> dict[str, Any]:
    target_out_dir.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex
    md_path = target_out_dir / "summary.md"
    junit_path = target_out_dir / "junit.xml"
    sarif_path = target_out_dir / "results.sarif.json"
    log_path = target_out_dir / "pipeline.log"

    cmd = [
        sys.executable,
        str(REPO_ROOT / "main_v5.py"),
        "--url", str(target["url"]),
        "--workflow", str(target["goal"]),
        "--run-id", run_id,
        "--report-md", str(md_path),
        "--report-junit", str(junit_path),
        "--report-sarif", str(sarif_path),
    ]
    if target.get("storage_state"):
        cmd.extend(["--storage-state", str(target["storage_state"])])
    elif target.get("no_auth", True):
        cmd.append("--no-auth")
    if target.get("seed_cmd"):
        cmd.extend(["--seed-cmd", str(target["seed_cmd"])])
    if target.get("setup_cmd"):
        cmd.extend(["--setup-cmd", str(target["setup_cmd"])])
    if target.get("teardown_cmd"):
        cmd.extend(["--teardown-cmd", str(target["teardown_cmd"])])
    if target.get("serialize_hooks"):
        cmd.append("--serialize-hooks")
    cmd.extend(extra_cli_args)

    t0 = time.monotonic()
    exit_code = 2
    try:
        with open(log_path, "w", encoding="utf-8") as lf:
            proc = subprocess.run(
                cmd,
                cwd=str(REPO_ROOT),
                env=dict(os.environ),
                stdout=lf,
                stderr=subprocess.STDOUT,
                timeout=timeout_s,
                check=False,
            )
            exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        exit_code = 124
    dur = round(time.monotonic() - t0, 1)

    run_dir = REPO_ROOT / "qa-artifacts" / run_id
    ab = {}
    if run_dir.exists():
        cands = sorted(run_dir.rglob("*ablation*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for c in cands:
            try:
                ab = json.loads(c.read_text(encoding="utf-8"))
                break
            except Exception:
                pass
    bug_total = 0
    bug_p = run_dir / "output" / "runtime_bug_audit.json"
    if bug_p.exists():
        try:
            bug_total = int((json.loads(bug_p.read_text(encoding="utf-8")).get("summary") or {}).get("total") or 0)
        except Exception:
            pass

    return {
        "id": str(target["id"]),
        "url": str(target["url"]),
        "run_id": run_id,
        "exit_code": exit_code,
        "duration_s": dur,
        "mutation_score": ab.get("mutation_score"),
        "killed_direct": int(ab.get("killed_direct_count") or 0),
        "killed_coupled": int(ab.get("killed_coupled_count") or 0),
        "survived": int(ab.get("survived_count") or 0),
        "infra_error": int(ab.get("infra_error_count") or 0),
        "runtime_bugs": bug_total,
        "sarif_path": str(sarif_path),
        "output_dir": str(target_out_dir),
    }


def run_suite(
    manifest_path: str | Path,
    *,
    workers: Optional[int] = None,
    output_base: Optional[str | Path] = None,
    extra_cli_args: Optional[list[str]] = None,
    report_md: Optional[str | Path] = None,
    report_sarif: Optional[str | Path] = None,
    target_timeout_s: int = 600,
    executor_fn: Optional[Callable[[dict[str, Any], Path], dict[str, Any]]] = None,
) -> tuple[int, dict[str, Any]]:
    """Run all targets in a suite manifest with bounded concurrency, merging SARIF and summaries."""
    manifest = load_suite_manifest(manifest_path)
    targets = manifest["targets"]
    eff_workers = max(1, int(workers if workers is not None else manifest.get("workers", 2)))
    suite_run_id = uuid.uuid4().hex[:12]
    base_dir = Path(output_base) if output_base is not None else (REPO_ROOT / "output")
    suite_dir = base_dir / f"suite_{suite_run_id}"
    suite_dir.mkdir(parents=True, exist_ok=True)
    cli_args = list(extra_cli_args or [])

    def _run_one(t: dict[str, Any]) -> dict[str, Any]:
        t_dir = suite_dir / str(t["id"])
        t_dir.mkdir(parents=True, exist_ok=True)
        if executor_fn is not None:
            return executor_fn(t, t_dir)
        return _default_execute_target(t, t_dir, extra_cli_args=cli_args, timeout_s=target_timeout_s)

    results_by_id: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers) as pool:
        fut_map = {pool.submit(_run_one, t): str(t["id"]) for t in targets}
        for fut in concurrent.futures.as_completed(fut_map):
            tid = fut_map[fut]
            try:
                results_by_id[tid] = fut.result()
            except Exception as exc:
                results_by_id[tid] = {
                    "id": tid,
                    "url": next((str(x["url"]) for x in targets if str(x["id"]) == tid), ""),
                    "exit_code": 2,
                    "error": str(exc),
                    "duration_s": 0.0,
                    "sarif_path": "",
                }

    ordered_results = [results_by_id[str(t["id"])] for t in targets]
    sarif_inputs = [
        (str(r["id"]), Path(r["sarif_path"]))
        for r in ordered_results
        if r.get("sarif_path")
    ]
    merged_sarif = merge_sarif_documents(sarif_inputs)
    suite_sarif_path = suite_dir / "suite_results.sarif"
    suite_sarif_path.write_text(json.dumps(merged_sarif, indent=2), encoding="utf-8")

    passed_count = sum(1 for r in ordered_results if int(r.get("exit_code", 2)) == 0)
    all_passed = passed_count == len(ordered_results) and len(ordered_results) > 0
    exit_code = 0 if all_passed else 2

    summary = {
        "suite_run_id": suite_run_id,
        "status": "PASS" if all_passed else "FAIL",
        "exit_code": exit_code,
        "workers": eff_workers,
        "total_targets": len(ordered_results),
        "passed_count": passed_count,
        "suite_dir": str(suite_dir),
        "suite_sarif": str(suite_sarif_path),
        "targets": ordered_results,
    }
    (suite_dir / "suite_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    md_text = render_suite_markdown(summary)
    (suite_dir / "suite_summary.md").write_text(md_text, encoding="utf-8")

    if report_md:
        p_md = Path(report_md)
        p_md.parent.mkdir(parents=True, exist_ok=True)
        p_md.write_text(md_text, encoding="utf-8")
    if report_sarif:
        p_s = Path(report_sarif)
        p_s.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(suite_sarif_path, p_s)

    return exit_code, summary
