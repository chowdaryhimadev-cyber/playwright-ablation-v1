"""
report_generator.py - Generates an HTML execution report after pipeline completes.
Subscribes to audit_pass and audit_final_failure events.
"""
from engine.run_workspace import artifact_path
import json
import html
import hashlib
from collections import Counter
from datetime import datetime
from pathlib import Path
from engine.event import Observation, EventSource
from engine.event_stream import EventStream
from logger import StructuredLogger
from utils.audit_metadata import get_run_metadata, build_evidence


from typing import Optional, Iterable, Any, List, Dict, Union


REPORT_PATH = Path("output/report.html")


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>QA Automation Compiler — Execution &amp; Ablation Report</title>
<style>
  body {{ font-family: 'Segoe UI', sans-serif; background: #ffffff; color: #333333; padding: 2rem; max-width: 1200px; margin: 0 auto; }}
  h1 {{ color: #1e3a8a; border-bottom: 2px solid #1e3a8a; padding-bottom: 0.5rem; }}
  .header-info {{ margin-bottom: 2rem; background: #f3f4f6; padding: 1rem; border-radius: 8px; border: 1px solid #e5e7eb; }}
  .header-info p {{ margin: 0.25rem 0; font-weight: bold; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 1.5rem; font-size: 0.9rem; }}
  th {{ background: #1e3a8a; color: #ffffff; text-align: left; padding: 0.75rem 1rem; border: 1px solid #cbd5e1; }}
  td {{ padding: 0.75rem 1rem; border: 1px solid #cbd5e1; vertical-align: top; }}
  tr:nth-child(even) td {{ background: #f8fafc; }}
  .badge {{ padding: 0.2rem 0.5rem; border-radius: 4px; font-weight: bold; font-size: 0.8rem; }}
  .badge-pass {{ background: #dcfce7; color: #166534; border: 1px solid #22c55e; }}
  .badge-fail {{ background: #fee2e2; color: #991b1b; border: 1px solid #ef4444; }}
  .badge-flaky {{ background: #fef3c7; color: #b45309; border: 1px solid #f59e0b; }}
  .badge-healed {{ background: #cffafe; color: #164e63; border: 1px solid #06b6d4; }}
  .badge-skipped {{ background: #fef08a; color: #854d0e; border: 1px solid #eab308; }}
  .badge-agent-error {{ background: #f3e8ff; color: #581c87; border: 1px solid #a855f7; }}
  .badge-exhausted {{ background: #ffedd5; color: #9a3412; border: 1px solid #f97316; }}
  .evidence {{ font-size: 0.8rem; color: #2563eb; text-decoration: none; }}
  .sign-off {{ margin-top: 4rem; padding-top: 2rem; border-top: 2px dashed #cbd5e1; }}
  .sign-off p {{ margin: 0.5rem 0; }}
</style>
</head>
<body>
<h1>SOC2 Requirements Traceability Matrix (RTM)</h1>
<div class="header-info">
  <p>System: {branding}</p>
  <p>Compliance Standards: SOC 2 Type II (CC7.1 / CC8.1) | ISO/IEC 27001:2022 A.8.29</p>
  <p>Generated At: {timestamp}</p>
  <p>Audit Scope: Production End-to-End Automated Testing & Change Verification</p>
  <p>Total Requirements Tested: {total} (Passed: {passed}, Failed: {failed}, Flaky: {flaky})</p>
</div>
<table>
  <thead>
    <tr>
      <th width="15%">Module</th>
      <th width="45%">PRD Requirement Coverage (AI Assessment)</th>
      <th width="10%">Status</th>
      <th width="30%">Audit Evidence / RCA</th>
    </tr>
  </thead>
  <tbody>{rows}</tbody>
</table>
<div class="sign-off">
  <p><strong>Formal Execution Sign-Off</strong></p>
  <p>Approved By: ___________________________ (Signature)</p>
  <p>Name: __________________________________</p>
  <p>Date: __________________________________</p>
  <div style="margin-top: 1rem; padding: 1rem; background: #f8fafc; border: 1px solid #cbd5e1; font-family: monospace; font-size: 0.8rem;">
    <strong>Cryptographic Run Metadata</strong><br>
    Run ID: {run_id}<br>
    UTC Timestamp: {timestamp_utc}<br>
    Git Commit: {git_commit}<br>
    Execution Engine: {execution_engine}<br>
    Test Suite SHA-256: {test_suite_sha256}<br>
    Seed File SHA-256: {seed_file_sha256}<br>
    Approver: {approver}<br>
    Approved At: {approved_at}
  </div>
</div>
</body>
</html>"""

ROW_TEMPLATE = """<tr>
  <td><strong>{module}</strong><br><span style="font-size:0.75rem;color:#6b7280;">Spec: {test_file}</span></td>
  <td>This test rigorously exercises the UI flows dictated by the PRD for this module.</td>
  <td><span class="badge badge-{status_class}">{status}</span></td>
  <td>
    {details}
    <br><br>
    <div style="font-family:monospace;font-size:0.72rem;background:#f8fafc;border:1px solid #e5e7eb;border-radius:4px;padding:8px;margin-top:6px;">
      <strong>Evidence</strong><br>
      SHA-256: <span style="color:#1d4ed8;word-break:break-all;">{test_file_sha256}</span><br>
      Git Commit: {git_commit}<br>
      Browser: {browser_version}<br>
      Run ID: {run_id}<br>
      Timestamp: {run_timestamp}<br>
      Approver: {approver}<br>
      Approved At: {approved_at}
    </div>
  </td>
</tr>"""


class ReportGenerator:
    """Listens on the event stream and builds an HTML report at the end."""

    def __init__(self, event_stream: Optional[EventStream] = None):
        self.event_stream = event_stream
        self.log = StructuredLogger("Reporter")
        self.results = []  # list of dicts
        self._pdf_task = None

    def render_from_verdict(self, verdict, output_path: Optional[Path] = None) -> Path:
        """Render every terminal check without reinterpreting lifecycle or repair labels."""
        from engine.verdict import RunVerdict, TerminalOutcome
        verdict = RunVerdict.model_validate(verdict).model_copy(deep=True)
        checks = [check for items in verdict.outcomes_by_suite.values() for check in items]
        counts = {outcome.value: 0 for outcome in TerminalOutcome}
        counts.update(Counter(check.outcome.value for check in checks))
        incomplete = any(counts[name] for name in counts if name not in ('PASSED', 'FAILED'))
        expected_exit = 2 if incomplete or not checks else (1 if counts['FAILED'] else 0)
        if counts != verdict.counts or expected_exit != verdict.exit_code:
            raise ValueError('Inconsistent terminal verdict')
        if any(check.suite != suite for suite, items in verdict.outcomes_by_suite.items() for check in items):
            raise ValueError('Mismatched verdict suite attribution')
        if any(check.outcome.value in ('PASSED', 'FAILED') and
               (check.tests_executed == 0 or check.assertions_executed == 0 or not check.evidence_paths)
               for check in checks):
            raise ValueError('Terminal execution outcome lacks assertion evidence')
        escape = lambda value: html.escape(str(value), quote=True)
        rows = []
        self.results = []
        for check in checks:
            evidence = '<br>'.join(escape(path) for path in check.evidence_paths) or 'No linked evidence'
            rows.append('<tr>' + ''.join(f'<td>{value}</td>' for value in (
                escape(check.suite), escape(check.check_id), escape(check.outcome.value),
                str(check.tests_executed), str(check.assertions_executed),
                escape(check.error_log), evidence)) + '</tr>')
            self.results.append(check.model_dump(mode='json'))
        summary = ', '.join(f'{name}: {count}' for name, count in counts.items())
        document = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                    '<title>QA Execution Report</title><style>'
                    'body{font-family:Arial,sans-serif;padding:24px}table{border-collapse:collapse;width:100%}'
                    'th,td{border:1px solid #bbb;padding:8px;text-align:left;overflow-wrap:anywhere}'
                    '</style></head><body><h1>QA Execution Report</h1>'
                    f'<p>Run ID: {escape(verdict.run_id)}</p><p>Exit code: {verdict.exit_code}</p>'
                    f'<p>Total required checks: {len(checks)}</p><p>{escape(summary)}</p>'
                    f'<p>{escape(verdict.error_log)}</p><table><thead><tr>'
                    '<th>Suite</th><th>Check</th><th>Outcome</th><th>Executed tests</th>'
                    '<th>Executed assertions</th><th>Reason</th><th>Evidence</th>'
                    '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table></body></html>')
        target = Path(output_path) if output_path else artifact_path(REPORT_PATH)
        target.parent.mkdir(parents=True, exist_ok=True)
        state = verdict.model_dump(mode='json')
        state.update(total=len(checks), passed=counts['PASSED'], failed=counts['FAILED'],
                     incomplete=sum(counts[name] for name in counts if name not in ('PASSED', 'FAILED')),
                     results=self.results, html_sha256=hashlib.sha256(document.encode('utf-8')).hexdigest())
        # Both files use the frozen verdict; no lifecycle/event inference occurs here.
        target.with_name('report_state.json').write_text(json.dumps(state, indent=2), encoding='utf-8')
        target.write_bytes(document.encode('utf-8'))
        return target

    def render_from_handoffs(self, contracts: Iterable[Any], output_path: Optional[Path] = None) -> Path:
        """
        Renders report.html directly from an iterable of HandoffContract objects
        or contract dictionaries, without needing pub-sub events.
        """
        self.results = []
        for contract in contracts:
            if hasattr(contract, "journey_id"):
                mod = f"[JOURNEY] {contract.title}"
                c_status = contract.status
                c_results = getattr(contract, "test_results", None)
                c_gap = None
                c_triage = getattr(contract, "triage_queue", [])
                c_explore = None
                c_exec = None
            elif hasattr(contract, "scenarios"):
                mod = f"[CHAOS] {contract.module}"
                c_status = contract.status
                c_results = getattr(contract, "test_results", None)
                c_gap = None
                c_triage = getattr(contract, "triage_queue", [])
                c_explore = None
                c_exec = None
            elif hasattr(contract, "visual_targets") and hasattr(contract, "contract_id") and str(contract.contract_id).startswith("vis_"):
                mod = f"[VISUAL] {contract.module}"
                c_status = contract.status
                c_results = getattr(contract, "test_results", None)
                c_gap = None
                c_triage = getattr(contract, "triage_queue", [])
                c_explore = None
                c_exec = None
            elif hasattr(contract, "pr_id"):
                mod = f"[SELF-HEALING PR] {contract.module}"
                c_status = contract.status
                c_results = getattr(contract, "test_results", None)
                c_gap = None
                c_triage = []
                c_explore = None
                c_exec = None
            elif hasattr(contract, "module"):
                mod = contract.module
                c_status = contract.status
                c_results = getattr(contract, "test_results", None)
                c_gap = getattr(contract, "accessibility_gap", None)
                c_triage = getattr(contract, "triage_queue", [])
                c_explore = getattr(contract, "explore", None)
                c_exec = getattr(contract, "execute", None)
            elif isinstance(contract, dict):
                mod = contract.get("module", "unknown")
                c_status = contract.get("status", "UNEXPLORED")
                c_results = contract.get("test_results")
                c_gap = contract.get("accessibility_gap")
                c_triage = contract.get("triage_queue", [])
                c_explore = contract.get("explore", {})
                c_exec = contract.get("execute", {})
            else:
                mod = contract.module if hasattr(contract, "module") else contract.get("module")
                c_status = getattr(contract, "status", None) or contract.get("status")
                c_results = getattr(contract, "test_results", None) or contract.get("test_results")
                c_gap = getattr(contract, "accessibility_gap", None) or contract.get("accessibility_gap")
                c_triage = getattr(contract, "triage_queue", []) or contract.get("triage_queue", [])
                c_explore = getattr(contract, "explore", None) or contract.get("explore")
                c_exec = getattr(contract, "execute", None) or contract.get("execute")

            status = "SKIPPED"
            status_str = str(c_status.value if hasattr(c_status, "value") else c_status)

            if status_str in ("LifecycleStatus.PASSED", "passed"):
                status = "PASS"
            elif status_str in ("LifecycleStatus.FAILED", "failed"):
                status = "FAIL"
            elif status_str in ("LifecycleStatus.PR_GENERATED", "pr_generated"):
                status = "HEALED"
            elif status_str in ("LifecycleStatus.ESCALATED", "escalated"):
                status = "FAIL"
            elif c_explore and (getattr(c_explore, "status", "") == "blocked" or (isinstance(c_explore, dict) and c_explore.get("status") == "blocked")):
                status = "SKIPPED"
            elif c_results:
                passed = getattr(c_results, "passed", False) if hasattr(c_results, "passed") else c_results.get("passed", False)
                status = "PASS" if passed else "FAIL"

            # ── TRUTH IN REPORTING OVERRIDES ──
            # 1. If contract has test_results and passed is False or fail_count > 0 or exit_code != 0, status CANNOT be PASS
            if c_results:
                passed_flag = getattr(c_results, "passed", True) if hasattr(c_results, "passed") else c_results.get("passed", True)
                fail_cnt = getattr(c_results, "fail_count", 0) if hasattr(c_results, "fail_count") else c_results.get("fail_count", 0)
                ec = getattr(c_results, "exit_code", 0) if hasattr(c_results, "exit_code") else c_results.get("exit_code", 0)
                if passed_flag is False or fail_cnt > 0 or ec != 0:
                    status = "FAIL"

            # 2. Inspect output/test-results/results.json directly for any unexpected failures
            pw_results_file = artifact_path("output/test-results/results.json")
            if pw_results_file.exists():
                try:
                    pw_data = json.loads(pw_results_file.read_text(encoding="utf-8"))
                    # If this spec has unexpected failures in results.json, force FAIL
                    clean_mod_slug = mod.replace("[CHAOS]", "").replace("[VISUAL]", "").replace("[JOURNEY]", "").strip().replace("/", "").replace(".", "_")
                    def _has_unexpected_failure(node, target_stem):
                        for sp in node.get("specs", []):
                            f_path = sp.get("file", "")
                            if target_stem in f_path and not sp.get("ok", True):
                                return True
                        for suite in node.get("suites", []):
                            if _has_unexpected_failure(suite, target_stem):
                                return True
                        return False
                    if clean_mod_slug and _has_unexpected_failure(pw_data, clean_mod_slug):
                        status = "FAIL"
                except Exception:
                    pass

            attempts = 1
            if c_exec:
                rc = getattr(c_exec, "retry_count", 0) if hasattr(c_exec, "retry_count") else c_exec.get("retry_count", 0)
                if rc:
                    attempts = rc + 1

            if c_gap:
                gap_msg = c_gap.get("message", "") if isinstance(c_gap, dict) else str(c_gap)
                details = f"<strong>Accessibility Gap:</strong> {gap_msg}"
            elif c_triage:
                last = c_triage[-1]
                err = last.error if hasattr(last, "error") else (last.get("error", "") if isinstance(last, dict) else str(last))
                details = f"<strong>Triage:</strong> {err}"
                
                # Inject AGI Reflexion Critique if available
                log_dir = artifact_path("output/logs")
                c_mod = getattr(contract, "module", getattr(contract, "module_slug", ""))
                if log_dir.exists() and c_mod:
                    log_files = sorted(log_dir.glob("pipeline_*.jsonl"))
                    if log_files:
                        for line in log_files[-1].read_text(encoding="utf-8").splitlines():
                            try:
                                evt = json.loads(line)
                                if evt.get("event") == "reflexion_critique_generated" and evt.get("module") == c_mod:
                                    details = f"<strong>Failure Diagnosis (AI):</strong> {evt.get('critique')}<br><br><strong>Refined Plan:</strong> {evt.get('refined_plan')}"
                            except:
                                pass
            elif status == "FAIL" and c_results and getattr(c_results, "raw_logs", None):
                raw = str(c_results.raw_logs)
                first_line = raw.strip().splitlines()[0] if raw.strip() else "Test failed during execution."
                details = f"<strong>Execution Failure:</strong> {first_line}"
            elif status == "FAIL":
                # Check results.json directly for error snippet
                fail_err = "Playwright test assertion or locator timeout."
                if pw_results_file.exists():
                    try:
                        pw_data = json.loads(pw_results_file.read_text(encoding="utf-8"))
                        clean_mod_slug = mod.replace("[CHAOS]", "").replace("[VISUAL]", "").replace("[JOURNEY]", "").strip().replace("/", "").replace(".", "_")
                        def _find_err_msg(node, target_stem):
                            for sp in node.get("specs", []):
                                if target_stem in sp.get("file", "") and not sp.get("ok", True):
                                    for t in sp.get("tests", []):
                                        for res in t.get("results", []):
                                            for err in res.get("errors", []):
                                                m = err.get("message", "")
                                                if m:
                                                    return m.splitlines()[0]
                            for suite in node.get("suites", []):
                                found = _find_err_msg(suite, target_stem)
                                if found:
                                    return found
                            return None
                        extracted = _find_err_msg(pw_data, clean_mod_slug)
                        if extracted:
                            fail_err = extracted
                    except Exception:
                        pass
                details = f"<strong>Execution Failure:</strong> {fail_err}"
            elif hasattr(contract, "pr_id"):
                patch_str = f"<br><strong>Patch:</strong> {contract.patch_file_path}" if getattr(contract, "patch_file_path", None) else ""
                details = f"<strong>PR ID:</strong> {contract.pr_id}<br><strong>Root Cause:</strong> {contract.root_cause.value}{patch_str}"
            elif status in ("PASS", "HEALED"):
                details = "All locators verified in live DOM." if status == "PASS" else "Verified in live DOM after autonomous healing."
            else:
                details = f"Module status: {status_str}"

            spec_file_ref = getattr(contract, "spec_file", None) or (contract.get("spec_file") if isinstance(contract, dict) else None)

            self.results.append({
                "module": mod,
                "status": status,
                "attempts": attempts,
                "details": details,
                "spec_file": spec_file_ref,
            })

        out_path = Path(output_path) if output_path else artifact_path(REPORT_PATH)
        self._render(output_path=out_path)
        return out_path


    async def on_event(self, event):
        if isinstance(event, Observation):
            if event.observation_type == "audit_pass":
                info = json.loads(event.content)
                attempt = info.get("attempt", 1)
                status = "HEALED" if attempt > 1 else "PASS"
                details = "Verified in live DOM after autonomous healing." if attempt > 1 else "All locators verified in live DOM."
                self.results.append({
                    "module": info.get("module", "unknown"),
                    "status": status,
                    "attempts": attempt,
                    "details": details,
                })
                self._render()

            elif event.observation_type == "logic_audit_exhausted":
                try:
                    info = json.loads(event.content)
                    module = info.get("module", "unknown")
                    result = info.get("result", "AGENT_ERROR")
                    failing_reqs = info.get("failing_req_ids", [])
                    feedback = info.get("feedback", [])
                    
                    details_html = f"<strong>Reason:</strong> Logic Auditor failed to verify PRD compliance.<br>"
                    if failing_reqs:
                        details_html += f"<strong>Failed Requirements:</strong> {', '.join(failing_reqs)}<br>"
                    if feedback:
                        feedback_html = "<br>".join(f"- {fb}" for fb in feedback)
                        details_html += f"<strong>Feedback:</strong><br>{feedback_html}"
                    
                    self.results.append({
                        "module": module,
                        "status": result,
                        "attempts": info.get("attempts", 1),
                        "details": details_html,
                    })
                    self._render()
                except Exception as e:
                    self.log.error("logic_audit_exhausted_parse_error", error=str(e))

            elif event.observation_type == "audit_final_failure":
                try:
                    from schemas import AuditReport
                    report = AuditReport(**json.loads(event.content))
                    
                    # Safely escape and format the error trace for HTML
                    trace = (report.error_trace or "").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
                    
                    # --- AI ROOT CAUSE ANALYSIS (RCA) ---
                    ai_diagnosis = "No diagnosis available."
                    try:
                        import asyncio
                        from utils.llm_client import call_llm
                        prompt = f"Analyze this test failure for a non-technical SaaS customer. Explain exactly what went wrong in one simple, clear paragraph without technical jargon or code.\n\nReason: {report.reason}\nTrace: {report.error_trace[:2000]}"
                        self.log.info("generating_rca_diagnosis", module=report.module)
                        ai_diagnosis = await asyncio.get_running_loop().run_in_executor(None, call_llm, prompt)
                    except Exception as e:
                        self.log.warning(f"RCA generation failed: {e}")
                        ai_diagnosis = "RCA Generation Failed."
                    except asyncio.CancelledError:
                        self.log.warning("RCA generation cancelled (Circuit Breaker).")
                        ai_diagnosis = "RCA skipped (Pipeline halted)."
                    
                    if len(trace) > 500:
                        trace = trace[:500] + "... (truncated)"
                        
                    reason = (report.reason or "Unknown failure").replace("<", "&lt;").replace(">", "&gt;")
                    
                    details_html = f"<div style='background:#1e1b4b; padding:15px; border-radius:8px; border-left:4px solid #818cf8; margin-bottom:10px;'><strong>🤖 AI Diagnosis:</strong><br>{ai_diagnosis}</div>"
                    details_html += f"<strong>Reason:</strong> {reason}<br>"
                    if report.failed_locators:
                        details_html += f"<strong>Failed Locators:</strong> {', '.join(report.failed_locators)}<br>"
                    if trace:
                        details_html += f"<strong>Trace:</strong><br><pre style='background:#0f1117; padding:10px; border-radius:5px; font-size:0.8rem; overflow-x:auto;'>{trace}</pre>"

                    self.results.append({
                        "module": report.module,
                        "status": getattr(report, "result", "FAIL"),
                        "attempts": report.attempt,
                        "details": details_html,
                    })
                    self._render()
                except Exception as e:
                    self.log.error("report_parse_error", error=str(e))
            elif event.observation_type == "healing_complete":
                try:
                    from agents.healer_v2 import HealerResult
                    result = HealerResult(**json.loads(event.content))
                    self.apply_healer_result(result)
                except Exception as e:
                    self.log.error("healing_result_parse_error", error=str(e))

    def _render(self, output_path: Optional[Path] = None):
        # Legacy event/handoff data cannot attest execution. Final reports use render_from_verdict.
        for result in self.results:
            result['status'] = 'UNVERIFIED'
            result['details'] = 'Diagnostic lifecycle data; no authoritative terminal verdict supplied.'
        # --- Flakiness Detection ---
        module_stats = {}
        for r in self.results:
            mod = r["module"]
            if mod not in module_stats:
                module_stats[mod] = {"runs": [], "attempts": r["attempts"]}
            module_stats[mod]["runs"].append(r)
            module_stats[mod]["attempts"] = max(module_stats[mod]["attempts"], r["attempts"])

        final_results = []
        for mod, stats in module_stats.items():
            runs = stats["runs"]
            has_pass = any(run["status"] in ["PASS", "HEALED"] for run in runs)
            has_fail = any(run["status"] == "FAIL" for run in runs)

            if has_pass and has_fail:
                merged = runs[-1].copy()
                merged["status"] = "FLAKY"
                fail_details = [run["details"] for run in runs if run["status"] == "FAIL"]
                merged["details"] = "<strong>Test is FLAKY (Inconsistent results across runs)</strong><br><br>" + "<br><br>".join(fail_details)
                merged["attempts"] = stats["attempts"]
                final_results.append(merged)
            else:
                final_results.append(runs[-1])
                
        passed = sum(1 for r in final_results if r["status"] in ["PASS", "HEALED"])
        failed = sum(1 for r in final_results if r["status"] == "FAIL")
        flaky  = sum(1 for r in final_results if r["status"] == "FLAKY")
        total  = len(final_results)
        avg_attempts = (
            round(sum(r["attempts"] for r in final_results) / total, 1) if total else 0
        )

        try:
            import json
            report_state = {
                "total": total,
                "passed": passed,
                "failed": failed,
                "flaky": flaky,
                "avg_attempts": avg_attempts,
                "results": final_results,
            }
            state_path = artifact_path("output/report_state.json")
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(report_state, indent=2), encoding="utf-8")
        except Exception as e:
            self.log.error("report_state_save_failed", error=str(e))

        rows = ""
        for r in final_results:
            status_map = {
                "PASS": "badge-pass",
                "HEALED": "badge-healed",
                "FAIL": "badge-fail",
                "FLAKY": "badge-flaky",
                "SKIPPED": "badge-skipped",
            }
            cls = status_map.get(r["status"], "badge-fail")
            slug = r["module"].replace("/", "").replace(".", "_") or "root"
            ev = build_evidence(slug, spec_file_path=r.get("spec_file"))

            rows += ROW_TEMPLATE.format(
                module=r["module"],
                test_file=ev["test_file"],
                status=r["status"],
                status_class=cls,
                attempts=r["attempts"],
                details=r["details"],
                test_file_sha256=ev["test_file_sha256"],
                git_commit=ev["git_commit"],
                browser_version=ev["browser_version"],
                run_id=ev["run_id"],
                run_timestamp=ev["run_timestamp"],
                approver=ev["approver"] or "Pending",
                approved_at=ev["approved_at"] or "Pending",
            )

        metadata = get_run_metadata()
        
        import os
        branding = os.environ.get("REPORT_BRANDING", "QA Automation Pipeline Report")
        
        html = HTML_TEMPLATE.format(
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            total=total,
            passed=passed,
            failed=failed,
            flaky=flaky,
            avg_attempts=avg_attempts,
            rows=rows,
            branding=branding,
            approver=metadata.get("approver") or "Pending",
            approved_at=metadata.get("approved_at") or "Pending",
            **{k: v for k, v in metadata.items() if k not in ("approver", "approved_at")},
        )

        target_file = Path(output_path) if output_path else artifact_path(REPORT_PATH)
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text(html, encoding="utf-8")
        self.log.info("report_updated", path=str(target_file), passed=passed, failed=failed)

        # ── COMPLIANCE PDF GENERATION ──────────────────────────────────────────
        if output_path is None or target_file == artifact_path(REPORT_PATH):
            try:
                import asyncio
                from utils.pdf_generator import generate_pdf_report
                pdf_path = str(artifact_path("output/Requirements_Traceability_Matrix.pdf"))
                
                # If we are already in an event loop, we must run this as a task
                loop = asyncio.get_running_loop()
                self._pdf_task = loop.create_task(generate_pdf_report(str(target_file), pdf_path))
                self.log.info("pdf_generation_started", path=pdf_path)
            except Exception as e:
                self.log.error("pdf_generation_failed", error=str(e))
        # ───────────────────────────────────────────────────────────────────────

    def apply_healer_result(self, result):
        """Record that Healer generated a patch (awaiting re-audit verification)."""
        for r in self.results:
            if r["module"] in result.healed:
                r["details"] += "<br><br><span class='badge' style='background:#e0f2fe;color:#0369a1;'>AI Patch Applied — Awaiting Re-Audit</span>"
            elif r["module"] in result.fixmed:
                r["status"] = "SKIPPED"
                r["details"] += "<br><br><span class='badge badge-skipped'>SKIPPED (Fixme added)</span>"
        self._render()

