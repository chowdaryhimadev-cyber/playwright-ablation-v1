"""Ephemeral PR-Diff Catching Mode (JiTTests-inspired verification runner).

Reads a git diff (or diff file), infers the high-risk user workflow affected by the PR,
executes Orchestrator_v5 in an isolated run, emits a machine-readable PR verdict,
and discards temporary POM/spec files so zero permanent test debt is committed.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


def extract_git_diff(repo_dir: str, base_ref: str = "HEAD~1", head_ref: str = "HEAD", diff_file: str | None = None) -> str:
    if diff_file:
        return Path(diff_file).read_text(encoding="utf-8", errors="replace")
    proc = subprocess.run(
        ["git", "diff", f"{base_ref}..{head_ref}"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout or ""


def infer_catching_workflow(diff_text: str) -> str:
    """Derive a targeted end-to-end catching workflow from a PR diff."""
    try:
        from utils.llm_client import call_llm
        prompt = (
            "You are a senior QA verification engineer. Given this git diff, write ONE concise, "
            "executable natural-language browser workflow (1-2 sentences) that verifies the changed "
            "functionality end-to-end and catches regressions.\n\n"
            f"<GIT_DIFF>\n{diff_text[:6000]}\n</GIT_DIFF>\n\n"
            "Return ONLY the workflow sentence, with no markdown or quotes."
        )
        res = call_llm(prompt)
        if isinstance(res, str) and len(res.strip()) > 12:
            return res.strip().strip('"').strip("'")
    except Exception:
        pass
    changed_files = [
        line[6:].strip() for line in diff_text.splitlines() if line.startswith("+++ b/")
    ][:5]
    scope = ", ".join(changed_files) if changed_files else "the updated flow"
    return f"Exercise {scope}, submit the primary form or action, and verify the updated state is visible"


def infer_diff_catching_obligations(diff_text: str) -> list[dict]:
    """Derive verifiable post-state obligations from changed code paths in git diff."""
    obligations = []
    changed_files = [
        line[6:].strip() for line in diff_text.splitlines() if line.startswith("+++ b/")
    ]
    idx = 1
    for f in changed_files[:3]:
        stem = Path(f).stem.replace("_", " ").replace("-", " ")
        obligations.append({
            "id": f"O{idx}",
            "description": f"Verify state transition in {stem} reflects PR changes",
            "kind": "to_be_visible",
            "provenance": "STATE_TRANSITION",
        })
        idx += 1
    if not obligations:
        obligations.append({
            "id": "O1",
            "description": "Verify updated workflow state transition",
            "kind": "to_be_visible",
            "provenance": "STATE_TRANSITION",
        })
    return obligations


def run_ephemeral_catch(
    url: str,
    diff_text: str,
    discard_ephemeral: bool = True,
) -> dict:
    workflow = infer_catching_workflow(diff_text)
    cmd = [
        sys.executable,
        "main_v5.py",
        "--url",
        url,
        "--no-auth",
        "--workflow",
        workflow,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    artifacts_root = Path("qa-artifacts")
    latest_run = max(
        (d for d in artifacts_root.iterdir() if d.is_dir() and (d / "verdict.json").exists()),
        key=lambda d: d.stat().st_mtime,
        default=None,
    )
    verdict = {}
    if latest_run:
        verdict = json.loads((latest_run / "verdict.json").read_text(encoding="utf-8"))
        if discard_ephemeral:
            for sub in ("output/pages", "output/tests"):
                target = latest_run / sub
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
    return {
        "workflow": workflow,
        "exit_code": proc.returncode,
        "run_id": latest_run.name if latest_run else None,
        "verdict": verdict,
        "pr_decision": "MERGE_SAFE" if proc.returncode == 0 else "BLOCK_PR",
        "ephemeral_cleaned": discard_ephemeral,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Ephemeral PR-Diff Catching Verification Runner")
    parser.add_argument("--url", required=True, help="Target app URL")
    parser.add_argument("--repo", default=".", help="Git repository path")
    parser.add_argument("--base", default="HEAD~1", help="Base git ref")
    parser.add_argument("--head", default="HEAD", help="Head git ref")
    parser.add_argument("--diff-file", default=None, help="Optional path to a .diff/.patch file")
    parser.add_argument("--keep-artifacts", action="store_true", help="Keep generated POM/spec files")
    args = parser.parse_args()

    diff_text = extract_git_diff(args.repo, args.base, args.head, args.diff_file)
    result = run_ephemeral_catch(args.url, diff_text, discard_ephemeral=not args.keep_artifacts)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["pr_decision"] == "MERGE_SAFE" else 1)


if __name__ == "__main__":
    main()
