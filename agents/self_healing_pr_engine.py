"""
agents/self_healing_pr_engine.py
==================================
Autonomous Self-Healing & Pull Request Engine (Phase 5 of 2026 Vision).
Deterministic, Closed-Loop Healing Engine:
1. Ingests failure diagnostics from `RCATriageAgent` (`TriageAnalysisModel`).
2. Changes only eligible semantic locator arguments in Page Object Models.
3. Gates all repairs through AST Gatekeeper Mode C in `.staging/heal/`.
4. Executes sandboxed Playwright verification re-tests.
5. On Success:
   - Emits Git Unified Diff (.patch file) in `output/pull-requests/`.
   - Emits structured PR summary markdown (`PR_SUMMARY.md`).
   - Retains isolated candidate evidence without promoting the original failure.
   - Emits `SelfHealingPRContract` to `qa-artifacts/triage/<slug>_pr_handoff.json`.
6. On Failure / Application Defect:
   - Reverts all temporary modifications cleanly (Zero Polluted State).
   - Generates Human Escalation Incident Report in `output/incidents/`.
"""
from __future__ import annotations
from engine.run_workspace import artifact_path, subprocess_environment
import os
import asyncio
import re
import difflib
import subprocess
import shutil
import uuid
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple
from datetime import datetime, timezone
from logger import StructuredLogger
from utils.naming import (
    get_module_slug,
    get_pom_path,
    get_spec_path,
    get_pom_class_name,
)
from schemas import (
    FailureRootCause,
    TriageAnalysisModel,
    SelfHealingPRContract,
    LifecycleStatus,
    TriageCategory,
)
log = StructuredLogger("SelfHealingPREngine")
STAGING_HEAL_DIR = Path(".staging/heal")
PR_OUTPUT_DIR = Path("output/pull-requests")
INCIDENTS_DIR = Path("output/incidents")
class SelfHealingPREngine:
    """
    Automated Self-Healing and Pull Request Generator.
    Executes deterministic repair strategies and guarantees AST compliance.
    """
    def __init__(
        self,
        pr_dir: Path | str = PR_OUTPUT_DIR,
        incidents_dir: Path | str = INCIDENTS_DIR,
        staging_dir: Path | str = STAGING_HEAL_DIR,
        triage_dir: Path | str = "qa-artifacts/triage",
    ):
        self.pr_dir = artifact_path(pr_dir)
        self.incidents_dir = artifact_path(incidents_dir)
        self.staging_dir = artifact_path(staging_dir)
        self.triage_dir = artifact_path(triage_dir)
        self.pr_dir.mkdir(parents=True, exist_ok=True)
        self.incidents_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
    def generate_unified_diff(
        self, original_text: str, healed_text: str, filepath: str
    ) -> str:
        """Generates git-style unified diff between original and healed code."""
        orig_lines = original_text.splitlines(keepends=True)
        healed_lines = healed_text.splitlines(keepends=True)
        rel_path = os.path.relpath(filepath, process_cwd := os.getcwd()).replace("\\", "/")
        diff = difflib.unified_diff(
            orig_lines,
            healed_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=3,
        )
        return "".join(diff)
    def generate_pr_markdown(
        self,
        contract: SelfHealingPRContract,
        triage: TriageAnalysisModel,
        diff_text: str,
    ) -> str:
        """Generates PR description markdown for GitHub/GitLab PRs."""
        retest = ('PASSED' if contract.retest_passed and contract.verification_exit_code == 0
                  and contract.repair_attempt_path else 'NOT VERIFIED')
        return f"""# Locator Repair Experiment: `{contract.pr_id}`
## Summary
- **Target Module:** `{contract.module}` (`{contract.module_slug}`)
- **Root Cause Hypothesis:** `{triage.root_cause.value}` (unverified)
- **Proposed Action:** `{triage.healing_strategy}`
- **Isolated Retest:** `{retest} (Exit Code: {contract.verification_exit_code})`
- **Repair Qualification:** `{contract.repair_qualification}`
- **Isolated Attempt Evidence:** `{contract.repair_attempt_path}`
- **Original Failure:** retained; this patch is an experimental candidate proposal.
---
## Root Cause Analysis
```text
{triage.stack_trace_snippet}
```
- **Failing Locator:** `{triage.failing_locator or 'N/A'}`
- **Repaired Locator:** `{triage.repaired_locator or 'N/A'}`
---
## Surgical Git Diff
```diff
{diff_text}
```
---
## Compliance & Audit Trail
- **Protocol:** AGENTS.md Protocol v5 (Deterministic, Zero Static Data)
- **Execution Scope:** isolated candidate retest; behavior equivalence and failure cause remain unresolved.
- **Created At:** `{contract.created_at}`
"""
    def emit_incident_report(
        self,
        module: str,
        triage: TriageAnalysisModel,
        error_details: str,
        is_certified: bool = False,
    ) -> Optional[Path]:
        """Emits a formal human escalation incident report ONLY for post-certification regressions."""
        if not is_certified:
            log.warning("incident_suppressed_for_uncertified_spec", module=module)
            return None
        slug = get_module_slug(module)
        incident_file = self.incidents_dir / f"{slug}_incident.md"
        now = datetime.now(timezone.utc).isoformat()
        content = f"""# 🚨 Engineering Incident Report: {module}
**Generated:** `{now}`
**Module:** `{module}`
**Root Cause:** `{triage.root_cause.value}`
**Classification:** `HALTED — REQUIRES HUMAN RESOLUTION`
---
## Executive Summary
Autonomous healing was halted for module `{module}` because the failure root cause is `{triage.root_cause.value}`.
Automated repairs are forbidden from silently altering tests when real application bugs or infrastructure outages occur.
---
## Diagnostic Details
```text
{triage.stack_trace_snippet}
```
### Extended Error Logs
```text
{error_details[:2000]}
```
---
## Action Items for Engineering
1. Investigate whether this indicates an unexpected regression on the target application.
2. If this is an intended breaking UI change, update the PRD and rerun the autonomous pipeline with `--force-codegen`.
3. Review the linked execution evidence before changing application code or test expectations.
"""
        incident_file.write_text(content, encoding="utf-8")
        log.info("incident_report_generated", path=str(incident_file))
        return incident_file
    def patch_pom_locator(
        self, pom_path: Path, failing_text: str, repaired_text: str
    ) -> Tuple[bool, str]:
        """
        Surgically patches a locator in the Page Object Model file.
        Uses the AST patcher on a staged candidate and enforces locator-only integrity.
        """
        if not pom_path.exists():
            return False, ""
        original_code = pom_path.read_bytes().decode("utf-8")
        # Extract core name or text if failing_text is full call
        name_match = re.search(r"name:\s*[\'\"]([^\'\"]+)[\'\"]", failing_text, re.IGNORECASE)
        target_name = name_match.group(1) if name_match else failing_text
        # 1. Try surgical ast_patcher.js
        candidate_path = self.staging_dir / f"{uuid.uuid4().hex}_{pom_path.name}"
        candidate_path.write_bytes(original_code.encode("utf-8"))
        try:
            cmd = [
                "node",
                "validators/ast_patcher.js",
                str(candidate_path),
                re.escape(target_name),
                repaired_text,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30)
            if proc.returncode == 0 and "AST_PATCHER_SUCCESS" in proc.stdout:
                patched_code = candidate_path.read_bytes().decode("utf-8")
                from utils.repair_integrity import locator_only_repair
                return locator_only_repair(original_code, patched_code), patched_code
        except Exception as e:
            log.warning("ast_patcher_exec_error", error=str(e))
        finally:
            candidate_path.unlink(missing_ok=True)
        return False, original_code
    def patch_pom_navigation(self, pom_path: Path, base_url: str) -> Tuple[bool, str]:
        """
        Surgically repairs subpath navigation mismatches in a Page Object Model.
        If base_url contains a subpath (e.g. /todomvc/), transforms destructive root path
        `public override readonly path: string = '/';` into `''` so subpaths are preserved.
        """
        if not pom_path.exists():
            return False, ""
        original_code = pom_path.read_text(encoding="utf-8")
        from urllib.parse import urlparse
        parsed = urlparse(base_url)
        subpath = parsed.path.strip("/")
        healed = original_code
        if subpath:
            # Subpath detected in base_url: normalize path from '/' to ''
            healed = re.sub(
                r"(public\s+(?:override\s+)?readonly\s+path:\s*string\s*=\s*)['\"]/['\"];",
                r"\1'';",
                healed
            )
        if "super.goto(" in healed:
            healed = re.sub(
                r"super\.goto\(\s*['\"]/['\"]\s*\)",
                r"super.goto('')",
                healed
            )
        return (healed != original_code), healed
    async def attempt_healing(
        self,
        module: str,
        triage: TriageAnalysisModel,
        spec_path: Path,
        base_url: str,
        use_auth: bool = False,
        pom_path: Optional[Path] = None,
        qualification_status: Any = None,
        golden_baseline: Any = None,
    ) -> SelfHealingPRContract:
        """
        Executes end-to-end self-healing loop:
        1. Evaluates root cause.
        2. Patches candidate file in staging.
        3. Validates via AST Gatekeeper Mode C.
        4. Re-tests in Playwright sandbox.
        5. Emits Pull Request artifact (.patch + PR_SUMMARY.md) or incident report.
        """
        slug = get_module_slug(module)
        pr_id = f"pr_{slug}_heal_{uuid.uuid4().hex[:6]}"
        contract = SelfHealingPRContract(
            pr_id=pr_id,
            module=module,
            module_slug=slug,
            root_cause=FailureRootCause.UNKNOWN,
            triage_analysis=triage,
            status=LifecycleStatus.FAILED,
        )
        from schemas import QualificationStatus
        # Pre-Healing Type-Narrowed Guard Clause (Healenium Pure Baseline + e2e-inc Verify-Before-Promote)
        is_certified = (
            qualification_status == QualificationStatus.CERTIFIED
            or getattr(qualification_status, "value", "") == "CERTIFIED"
            or str(qualification_status).upper() == "CERTIFIED"
        )
        if not is_certified or golden_baseline is None:
            status_str = getattr(qualification_status, "value", str(qualification_status)) if qualification_status else "UNCERTIFIED"
            log.warning(
                "healing_blocked_uncertified_spec",
                module=module,
                status=status_str,
                reason="Pre-certification specs (DRAFT/PROBATION/CAPABILITY_GAP) are forbidden from entering Self-Healing",
            )
            contract.status = LifecycleStatus.ESCALATED
            contract.verification_logs = (
                f"POLICY_DENIED_UNCERTIFIED: Self-Healing is restricted to CERTIFIED tests with a persisted golden baseline. "
                f"Current status: {status_str}. Spec returned to Planner/Authoring."
            )
            contract.save(base_dir=self.triage_dir)
            return contract
        if triage.root_cause != FailureRootCause.LOCATOR_DRIFT:
            incident_file = self.emit_incident_report(module, triage, triage.stack_trace_snippet)
            contract.status = LifecycleStatus.ESCALATED
            contract.pr_summary_path = str(incident_file)
            contract.verification_logs = "Automatic repair is limited to locator drift; behavior changes remain unresolved"
            contract.save(base_dir=self.triage_dir)
            return contract
        # Telemetry Gate: Never heal away a failure that coincides with backend >= 400 or uncaught JS runtime errors.
        failed_net = getattr(triage, "failed_network_requests", None) or []
        console_errs = getattr(triage, "console_errors", None) or []
        telemetry_blob = f"{triage.stack_trace_snippet or ''}\n{getattr(triage, 'error_message', '') or ''}"
        if failed_net or console_errs or re.search(r"\b(?:status\s*(?:code)?\s*[:=]?\s*[45]\d{2}|HTTP\s+[45]\d{2}|Uncaught\s+(?:TypeError|ReferenceError|Error)|net::ERR_)\b", telemetry_blob, re.IGNORECASE):
            structured_summary = f"failed_network_requests={failed_net[:3]}, console_errors={console_errs[:3]}" if (failed_net or console_errs) else telemetry_blob[:1500]
            incident_file = self.emit_incident_report(
                module,
                triage,
                f"Runtime network/console telemetry failure detected; healing blocked:\n{structured_summary}",
            )
            contract.status = LifecycleStatus.ESCALATED
            contract.pr_summary_path = str(incident_file)
            contract.verification_logs = "Healing blocked by runtime network/console telemetry gate (potential real application regression)"
            contract.save(base_dir=self.triage_dir)
            return contract
        # Resolve candidate POM or target file to patch
        pom_file = pom_path if pom_path and pom_path.exists() else get_pom_path(module)
        target_file_to_patch = pom_file
        if not pom_file.exists():
            # Module might be a journey, adversarial, or visual spec
            # Search spec for imported Page Object Models if locator drift
            found_pom = None
            if spec_path.exists():
                spec_text = spec_path.read_text(encoding="utf-8")
                imported_poms = re.findall(r"import\s*\{\s*(\w+)\s*\}\s*from\s*['\"](?:\.\./)+pages/(\w+)['\"]", spec_text)
                for class_name, file_slug in imported_poms:
                    cand_pom = artifact_path("output/pages") / f"{file_slug}.ts"
                    if cand_pom.exists():
                        cand_text = cand_pom.read_text(encoding="utf-8")
                        if triage.failing_locator and triage.failing_locator in cand_text:
                            found_pom = cand_pom
                            break
            if found_pom and found_pom.exists() and triage.root_cause in (FailureRootCause.LOCATOR_DRIFT, FailureRootCause.MODAL_INTERCEPTION):
                pom_file = found_pom
                target_file_to_patch = pom_file
            else:
                log.error("no_target_file_found_for_healing", module=module, spec=str(spec_path))
                contract.status = LifecycleStatus.ESCALATED
                contract.save(base_dir=self.triage_dir)
                return contract
        original_text = target_file_to_patch.read_bytes().decode("utf-8")
        healed_text = original_text
        # Strategy 1: LOCATOR_DRIFT -> Surgical POM Locator Replacement
        if triage.root_cause == FailureRootCause.LOCATOR_DRIFT:
            if not triage.failing_locator or not triage.repaired_locator:
                contract.status = LifecycleStatus.ESCALATED
                contract.save(base_dir=self.triage_dir)
                return contract
            success, healed_text = self.patch_pom_locator(
                target_file_to_patch, triage.failing_locator, triage.repaired_locator
            )
            if not success or healed_text == original_text:
                log.warning("failed_to_patch_locator", target=str(target_file_to_patch))
                contract.status = LifecycleStatus.ESCALATED
                contract.save(base_dir=self.triage_dir)
                return contract
        # ── Step 2: Validate via AST Gatekeeper Mode B (Targeted Pair) or Mode C ─────────────
        from utils.repair_integrity import locator_only_repair
        if not locator_only_repair(original_text, healed_text):
            contract.status = LifecycleStatus.ESCALATED
            contract.verification_logs = "Repair integrity rejected changes beyond locator arguments"
            contract.save(base_dir=self.triage_dir)
            return contract
        from engine.run_workspace import current_workspace
        owner = current_workspace()
        if not owner:
            contract.status = LifecycleStatus.ESCALATED
            contract.verification_logs = "Repair execution requires an owned run workspace"
            contract.save(base_dir=self.triage_dir)
            return contract
        owner.owned(target_file_to_patch)
        owner.owned(spec_path)
        original_spec = spec_path.read_bytes()
        staged_file = self.staging_dir / f"{uuid.uuid4().hex}_{target_file_to_patch.name}"
        staged_file.write_bytes(healed_text.encode("utf-8"))
        is_pom = "page" in target_file_to_patch.name.lower()
        if is_pom and pom_path and spec_path and spec_path.exists():
            val_cmd = ["node", "validators/ast_validator.js", str(staged_file), str(spec_path)]
        elif not is_pom and pom_path and pom_path.exists():
            val_cmd = ["node", "validators/ast_validator.js", str(pom_path), str(staged_file)]
        else:
            val_cmd = ["node", "validators/ast_validator.js", str(staged_file)]
        val_proc = subprocess.run(
            val_cmd,
            capture_output=True,
            env=subprocess_environment(),
            text=True,
            check=False,
            timeout=30,
        )
        if val_proc.returncode != 0:
            err = val_proc.stderr or val_proc.stdout
            log.error("healing_ast_validation_failed", error=err)
            if staged_file.exists():
                staged_file.unlink()
            contract.status = LifecycleStatus.ESCALATED
            contract.verification_logs = f"AST Gatekeeper Rejected: {err}"
            contract.save(base_dir=self.triage_dir)
            return contract
        # ── Step 2b: Validate via Meta LLM-as-a-Judge Quality Gate ────────────
        try:
            from agents.judge_agent import JudgeAgent
            judge = JudgeAgent(threshold=4.0)
            is_pom = "page" in target_file_to_patch.name.lower()
            pom_content = healed_text if is_pom else (pom_path.read_text(encoding="utf-8") if pom_path and pom_path.exists() else "")
            spec_content = healed_text if not is_pom else (spec_path.read_text(encoding="utf-8") if spec_path and spec_path.exists() else "")
            judge_eval = judge.evaluate(
                module_name=triage.module,
                requirements_text=getattr(triage, "test_title", "") or getattr(triage, "hypothesis", ""),
                pom_code=pom_content,
                spec_code=spec_content,
                use_llm=False
            )
            log.info(
                "healing_judge_evaluation_completed",
                module=triage.module,
                score=judge_eval.overall_score,
                passed=judge_eval.passed
            )
            if not judge_eval.passed:
                log.error("healing_judge_evaluation_failed", score=judge_eval.overall_score, critique=judge_eval.critique)
                if staged_file.exists():
                    staged_file.unlink()
                contract.status = LifecycleStatus.ESCALATED
                contract.verification_logs = f"LLM Quality Judge Rejected ({judge_eval.overall_score}/5.0): {judge_eval.critique}"
                contract.save(base_dir=self.triage_dir)
                return contract
        except Exception as _judge_err:
            contract.status = LifecycleStatus.ESCALATED
            contract.verification_logs = "Repair quality gate unavailable"
            contract.save(base_dir=self.triage_dir)
            staged_file.unlink(missing_ok=True)
            return contract
        # ──────────────────────────────────────────────────────────────────────
        # ── Step 3: Sandboxed Playwright Re-Test ──────────────────────────────
        # Freeze the original inputs; retest only a copied source closure.
        if (target_file_to_patch.read_bytes() != original_text.encode("utf-8")
                or spec_path.read_bytes() != original_spec):
            contract.status = LifecycleStatus.ESCALATED
            contract.verification_logs = "Repair inputs changed during validation"
            contract.save(base_dir=self.triage_dir)
            staged_file.unlink(missing_ok=True)
            return contract
        try:
            from engine.repair_attempts import prepare_repair, retest_repair
            from schemas import HandoffContract
            if base_url != owner.target_url:
                raise ValueError("Repair target does not match the owned run")
            handoff = HandoffContract.load(module)
            fixtures = list(handoff.api_fixtures) if handoff else []
            attempt = prepare_repair(owner, module, spec_path, target_file_to_patch,
                                     healed_text.encode("utf-8"), use_auth)
            contract.repair_attempt_path = str(attempt.directory / 'prepared.json')
            result, terminal = await retest_repair(attempt, use_auth, fixtures)
            contract.repair_attempt_path = str(terminal)
            test_passed = (result.passed and spec_path.read_bytes() == original_spec
                           and target_file_to_patch.read_bytes() == original_text.encode("utf-8"))
            contract.verification_exit_code = result.exit_code if test_passed else 2
            contract.verification_logs = "Evidence: " + ", ".join(result.evidence_paths)
            contract.retest_passed = test_passed
            if test_passed:
                # ── Step 4: Success -> Generate Pull Request Artifacts ───────
                diff_text = self.generate_unified_diff(
                    original_text, healed_text, str(target_file_to_patch)
                )
                contract.unified_diff = diff_text
                contract.target_files = [str(target_file_to_patch)]
                contract.verified = False
                contract.status = LifecycleStatus.PR_GENERATED
                # Write .patch file
                patch_file = self.pr_dir / f"{pr_id}_self_heal.patch"
                patch_file.write_text(diff_text, encoding="utf-8")
                contract.patch_file_path = str(patch_file)
                # Write PR Summary
                pr_summary_md = self.generate_pr_markdown(contract, triage, diff_text)
                summary_file = self.pr_dir / f"{pr_id}_PR_SUMMARY.md"
                summary_file.write_text(pr_summary_md, encoding="utf-8")
                contract.pr_summary_path = str(summary_file)
                contract.save(base_dir=self.triage_dir)
                log.info("self_healing_pr_generated", pr_id=pr_id, patch=str(patch_file))
                return contract
            else:
                # ── Step 5: Failure -> Clean Rollback ─────────────────────────
                log.warning("self_healing_isolated_retest_failed", exit_code=contract.verification_exit_code)
                incident_file = self.emit_incident_report(
                    module, triage, result.runner_error or "Repair behavioral verification did not pass"
                )
                contract.status = LifecycleStatus.ESCALATED
                contract.pr_summary_path = str(incident_file)
                contract.save(base_dir=self.triage_dir)
                return contract
        except asyncio.CancelledError:
            contract.verified = False
            contract.retest_passed = False
            contract.unified_diff = ""
            contract.status = LifecycleStatus.ESCALATED
            contract.verification_exit_code = 2
            contract.verification_logs = "Repair verification interrupted; original sources were not patched"
            contract.save(base_dir=self.triage_dir)
            raise
        except Exception as exc:
            log.error("self_healing_retest_exception", error=str(exc))
            # Only the isolated candidate was patched; never overwrite original source changes.
            contract.verified = False
            contract.retest_passed = False
            contract.unified_diff = ""
            contract.verification_exit_code = 2
            contract.status = LifecycleStatus.ESCALATED
            contract.save(base_dir=self.triage_dir)
            return contract
        finally:
            if staged_file.exists():
                staged_file.unlink()
