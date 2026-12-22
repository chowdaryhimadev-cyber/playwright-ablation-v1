"""Fail closed if a repair changes anything beyond semantic locator arguments or cheats assertions."""
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

_FORBIDDEN_REPAIR_PATTERNS = (
    (re.compile(r"\bforce\s*:\s*true\b", re.I), "force: true is forbidden in repairs"),
    (re.compile(r"\bwaitForTimeout\s*\(", re.I), "waitForTimeout() is forbidden in repairs"),
    (re.compile(r"\bsetTimeout\s*\(", re.I), "setTimeout() is forbidden in repairs"),
    (re.compile(r"\btest\.(?:skip|fixme)\s*\(", re.I), "test.skip/test.fixme is forbidden in repairs"),
)
_OUTCOME_MARKER_RE = re.compile(r"\[(?:CHECKPOINT:\s*WORKFLOW_OUTCOME|PROVENANCE:\s*EXPLICIT_INTENT)\b")
_EXPECT_CALL_RE = re.compile(r"\bexpect\s*\(([^)]+)\)")
_HOLLOW_EXPECT_ARG_RE = re.compile(r"^\s*(?:true|false|1|0|null|undefined|['\"][^'\"]*['\"])\s*$", re.I)


def _count_meaningful_assertions(spec_code: str) -> int:
    count = 0
    for m in _EXPECT_CALL_RE.finditer(spec_code or ""):
        arg = m.group(1)
        if not _HOLLOW_EXPECT_ARG_RE.match(arg):
            count += 1
    return count


def locator_only_repair(before: str, after: str) -> bool:
    inspector = Path(__file__).resolve().parents[1] / "validators" / "repair_integrity.js"
    process = subprocess.run(["node", str(inspector)],
                             input=json.dumps({"before": before, "after": after}).encode("utf-8"),
                             capture_output=True, timeout=30)
    if process.returncode:
        return False
    result = json.loads(process.stdout)
    return result.get("passed") is True and result.get("assertions_unchanged") is True


def monotonic_spec_repair(before: str, after: str) -> bool:
    """Allow spec repairs that never delete or weaken assertions."""
    inspector = Path(__file__).resolve().parents[1] / "validators" / "repair_integrity.js"
    process = subprocess.run(["node", str(inspector)],
                             input=json.dumps({"before": before, "after": after, "mode": "monotonic_spec"}).encode("utf-8"),
                             capture_output=True, timeout=30)
    if process.returncode:
        return False
    result = json.loads(process.stdout)
    return result.get("passed") is True


def validate_active_healer_patch(
    *,
    before_pom: str,
    after_pom: str,
    before_spec: str,
    after_spec: str | None = None,
    pom_path: Path | None = None,
    spec_path: Path | None = None,
    strictly_additive_assertions: bool = False,
) -> tuple[bool, str]:
    """Validate an ActiveHealer candidate patch through anti-cheat, monotonic_spec_repair, and ast_validator.js.

    Returns `(True, "ok")` or `(False, "<status_code>: <reason>")` where `<status_code>` is
    `rejected_integrity` or `rejected_ast`.
    """
    eff_spec = before_spec if after_spec is None else after_spec

    # 1. Anti-cheat pattern guard (POM and spec)
    for rx, msg in _FORBIDDEN_REPAIR_PATTERNS:
        if rx.search(after_pom) or rx.search(eff_spec):
            return False, f"rejected_integrity: {msg}"

    # 2. Protect WORKFLOW_OUTCOME / EXPLICIT_INTENT assertions & monotonic spec integrity
    if eff_spec != before_spec or strictly_additive_assertions:
        if len(_OUTCOME_MARKER_RE.findall(eff_spec)) < len(_OUTCOME_MARKER_RE.findall(before_spec)):
            return False, "rejected_integrity: deleted WORKFLOW_OUTCOME or EXPLICIT_INTENT assertion"
        before_cnt = _count_meaningful_assertions(before_spec)
        after_cnt = _count_meaningful_assertions(eff_spec)
        if strictly_additive_assertions:
            if after_cnt <= before_cnt:
                return False, "rejected_integrity: ablation tightening must strictly add at least one meaningful assertion"
        elif after_cnt < before_cnt:
            return False, "rejected_integrity: patch reduced total meaningful assertion count"
        if eff_spec != before_spec and not monotonic_spec_repair(before_spec, eff_spec):
            return False, "rejected_integrity: monotonic_spec_repair rejected weakened/removed assertion"

    # 3. Static AST gate (validators/ast_validator.js) on staged candidate files
    repo_root = Path(__file__).resolve().parents[1]
    ast_validator = repo_root / "validators" / "ast_validator.js"
    if ast_validator.exists():
        # Stage beside original pom/spec preserving the run's output/ root for Rule 10
        if pom_path is not None and spec_path is not None and pom_path.parent.exists() and spec_path.parent.exists():
            resolved_pom = pom_path.resolve()
            output_root = next(
                (p for p in resolved_pom.parents if p.name.lower() == "output"),
                resolved_pom.parent.parent if resolved_pom.parent.name.lower() == "pages" else resolved_pom.parent,
            )
            ast_env = dict(os.environ)
            ast_env["QA_WORKSPACE_OUTPUT"] = str(output_root)
            tmp_pom = pom_path.parent / f".heal_cand_{pom_path.name}"
            tmp_spec = spec_path.parent / f".heal_cand_{spec_path.name}"
            # Point temp spec's POM import at temp pom name
            pom_stem = pom_path.stem
            tmp_pom_stem = tmp_pom.stem
            staged_spec = eff_spec.replace(f"/{pom_stem}'", f"/{tmp_pom_stem}'").replace(f'/{pom_stem}"', f'/{tmp_pom_stem}"')
            try:
                tmp_pom.write_text(after_pom, encoding="utf-8")
                tmp_spec.write_text(staged_spec, encoding="utf-8")
                proc = subprocess.run(
                    ["node", str(ast_validator), str(tmp_pom), str(tmp_spec)],
                    cwd=str(repo_root),
                    env=ast_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    err = (proc.stdout or proc.stderr or "AST validation failed").strip()
                    return False, f"rejected_ast: {err[:400]}"
            finally:
                tmp_pom.unlink(missing_ok=True)
                tmp_spec.unlink(missing_ok=True)
        else:
            with tempfile.TemporaryDirectory() as td:
                td_out = Path(td) / "output"
                pages_dir = td_out / "pages"
                tests_dir = td_out / "tests"
                pages_dir.mkdir(parents=True, exist_ok=True)
                tests_dir.mkdir(parents=True, exist_ok=True)
                tmp_pom = pages_dir / "CandidatePage.ts"
                tmp_spec = tests_dir / "candidate.spec.ts"
                tmp_pom.write_text(after_pom, encoding="utf-8")
                tmp_spec.write_text(eff_spec, encoding="utf-8")
                ast_env = dict(os.environ)
                ast_env["QA_WORKSPACE_OUTPUT"] = str(td_out.resolve())
                proc = subprocess.run(
                    ["node", str(ast_validator), str(tmp_pom), str(tmp_spec)],
                    cwd=str(repo_root),
                    env=ast_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    err = (proc.stdout or proc.stderr or "AST validation failed").strip()
                    return False, f"rejected_ast: {err[:400]}"

    return True, "ok"
