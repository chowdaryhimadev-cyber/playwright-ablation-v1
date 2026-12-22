"""Deterministic CI/CD exporters: Markdown PR summary, JUnit XML, and SARIF v2.1.0."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def _derive_overall_status(report: dict[str, Any]) -> str:
    if report.get("status") == "skipped_no_impacted_specs":
        return "SKIPPED_NO_IMPACTED_SPECS"
    if report.get("failure_class") == "COMPACTION_OVERFLOW" or report.get("compaction_overflow"):
        return "COMPACTION_OVERFLOW"
    budget = report.get("budget_status") or {}
    if report.get("BUDGET_EXCEEDED") or (isinstance(budget, dict) and (budget.get("BUDGET_EXCEEDED") or budget.get("exceeded"))):
        return "BUDGET_EXCEEDED"
    if report.get("flaky") or report.get("quarantined_specs"):
        if report.get("verdict") in ("KILLED", "PASS"):
            return "FLAKY"
    verdict = str(report.get("verdict") or "").upper()
    if verdict in ("KILLED", "PASS"):
        return "PASS"
    return "FAIL"


def _is_app_regression_entry(item: dict[str, Any]) -> bool:
    return (
        item.get("classification") == "app_regression"
        or item.get("detailed_verdict") == "APP_REGRESSION"
        or str(item.get("verdict") or "").upper() == "APP_REGRESSION"
    )


def render_markdown_summary(report: dict[str, Any]) -> str:
    """Render a compact PR-comment-ready Markdown summary from a run/ablation report."""
    badge = _derive_overall_status(report)
    single_res = report.get("single_action_results") or []
    killed_direct = report.get("killed_direct_count")
    if killed_direct is None:
        killed_direct = sum(
            1 for r in single_res
            if r.get("detailed_verdict") == "KILLED_DIRECT"
            or (r.get("classification") == "killed" and r.get("detailed_verdict") != "KILLED_COUPLED")
        )
    killed_coupled = report.get("killed_coupled_count")
    if killed_coupled is None:
        killed_coupled = sum(1 for r in single_res if r.get("detailed_verdict") == "KILLED_COUPLED")
    survived = report.get("survived_count")
    if survived is None:
        survived = sum(1 for r in single_res if r.get("classification") == "survived")
    app_regression = report.get("app_regression_count")
    if app_regression is None:
        app_regression = sum(1 for r in single_res if _is_app_regression_entry(r))
        if not single_res and str(report.get("verdict") or "").upper() == "APP_REGRESSION":
            app_regression = 1
    infra_errors = report.get("infra_error_count")
    if infra_errors is None:
        infra_errors = sum(
            1 for r in single_res
            if r.get("classification") == "errored" and not _is_app_regression_entry(r)
        )
    budget_obj = report.get("budget_status") or {}
    cap_reached = bool(report.get("CAP_REACHED") or budget_obj.get("CAP_REACHED") or budget_obj.get("cap_reached"))
    budget_exceeded = bool(report.get("BUDGET_EXCEEDED") or budget_obj.get("BUDGET_EXCEEDED") or budget_obj.get("exceeded"))
    score = report.get("mutation_score")
    score_str = f"{score:.2%}" if isinstance(score, (int, float)) else "N/A"
    pre_score = report.get("pre_hardening_score")
    pre_score_str = f"{pre_score:.2%}" if isinstance(pre_score, (int, float)) else "N/A"
    post_score = report.get("post_hardening_score")
    if post_score is None and pre_score is not None:
        post_score = score
    post_score_str = f"{post_score:.2%}" if isinstance(post_score, (int, float)) else "N/A"
    flaky_count = len(report.get("quarantined_specs") or []) + (1 if report.get("flaky") and not report.get("quarantined_specs") else 0)
    duration = budget_obj.get("elapsed_seconds") or report.get("duration_seconds") or 0
    pr_diff = report.get("pr_diff_filter") or {}
    sel_count = len(pr_diff.get("selected_specs") or [])
    skip_count = len(pr_diff.get("skipped_specs") or [])

    lines = [
        f"## Playwright Ablation Gate — **{badge}**",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Mutation Score | `{score_str}` |",
        f"| Pre-Hardening Score | `{pre_score_str}` |",
        f"| Post-Hardening Score | `{post_score_str}` |",
        f"| KILLED_DIRECT | `{killed_direct}` |",
        f"| KILLED_COUPLED | `{killed_coupled}` |",
        f"| SURVIVED | `{survived}` |",
        f"| INFRA_ERROR | `{infra_errors}` |",
        f"| APP_REGRESSION | `{app_regression}` |",
        f"| CAP_REACHED | `{cap_reached}` |",
        f"| BUDGET_EXCEEDED | `{budget_exceeded}` |",
        f"| Flaky Specs | `{flaky_count}` |",
        f"| Duration | `{duration}s` |",
        f"| PR-Diff Scope | `{sel_count}` selected / `{skip_count}` skipped |",
    ]

    survived_muts = report.get("survived_mutations") or []
    if survived_muts:
        lines.extend(["", "### Survived Mutations (Assertion Gaps)"])
        for m in survived_muts:
            lines.append(
                f"- Step `{m.get('step_index')}` (`{m.get('mutation_id')}`): "
                f"`{m.get('action_kind')}` on `{m.get('target_property')}` (`{m.get('action_role')}`)"
            )

    net_fatals = report.get("network_fatal_errors") or []
    if net_fatals:
        lines.extend(["", "### Same-Origin Fatal Network Errors"])
        for nf in net_fatals:
            lines.append(f"- `{nf.get('method')} {nf.get('url')}` → `{nf.get('status')}` ({nf.get('reason')})")

    triage = report.get("failure_triage") or {}
    drift = triage.get("drift_suggestions") or report.get("drift_suggestions") or []
    if drift:
        lines.extend(["", "### Locator-Drift Suggestions (Read-Only)"])
        for d in drift:
            lines.append(f"- `{d.get('suggested_locator')}` (score `{d.get('score')}`)")

    overflow = report.get("compaction_overflow") or (report if report.get("failure_class") == "COMPACTION_OVERFLOW" else None)
    if isinstance(overflow, dict) and overflow.get("recommended_scope"):
        lines.extend([
            "",
            f"### Compaction Overflow",
            f"- Recommended re-capture scope: `{overflow.get('recommended_scope')}`",
        ])

    bug_audit = report.get("runtime_bug_audit") or {}
    bug_findings = report.get("runtime_bug_findings") or (bug_audit.get("findings") if isinstance(bug_audit, dict) else None)
    if isinstance(bug_findings, list):
        lines.extend(["", "### Runtime Bug Audit (Zero-Token Deterministic)"])
        if not bug_findings:
            lines.append("- No runtime defects detected (`0` errors, `0` warnings).")
        else:
            lines.extend([
                "| Rule ID | Level | Details |",
                "| --- | --- | --- |",
            ])
            for bf in bug_findings:
                rid = str(bf.get("rule_id") or "")
                lvl = str(bf.get("level") or "warning")
                msg = str(bf.get("message") or "").replace("|", "\\|")
                lines.append(f"| `{rid}` | `{lvl}` | {msg} |")

    return "\n".join(lines) + "\n"


def render_junit_xml(report: dict[str, Any]) -> str:
    """Render valid JUnit XML mapping single-action mutants and flaky baseline specs."""
    single_res = report.get("single_action_results") or []
    flaky_specs = report.get("quarantined_specs") or []

    coarse_app_reg = (
        not single_res
        and (
            int(report.get("app_regression_count") or 0) > 0
            or str(report.get("verdict") or "").upper() == "APP_REGRESSION"
        )
    )
    failures = sum(
        1 for r in single_res
        if r.get("classification") == "survived" or _is_app_regression_entry(r)
    ) + (1 if coarse_app_reg else 0)
    errors = sum(
        1 for r in single_res
        if r.get("classification") == "errored" and not _is_app_regression_entry(r)
    )
    total = len(single_res) + len(flaky_specs) + (1 if coarse_app_reg else 0)

    testsuites = ET.Element("testsuites")
    suite = ET.SubElement(
        testsuites,
        "testsuite",
        name="playwright-ablation-gate",
        tests=str(total),
        failures=str(failures),
        errors=str(errors),
    )

    pre_score = report.get("pre_hardening_score")
    post_score = report.get("post_hardening_score")
    if pre_score is not None or post_score is not None:
        props = ET.SubElement(suite, "properties")
        if pre_score is not None:
            ET.SubElement(props, "property", name="pre_hardening_score", value=str(pre_score))
        if post_score is not None:
            ET.SubElement(props, "property", name="post_hardening_score", value=str(post_score))

    for m in single_res:
        tc = ET.SubElement(
            suite,
            "testcase",
            classname="ablation.single_action",
            name=f"{m.get('mutation_id', 'm')} step={m.get('step_index')} {m.get('action_kind', '')}({m.get('target_property', '')})",
        )
        cls = m.get("classification")
        det = m.get("detailed_verdict")
        if _is_app_regression_entry(m):
            fail = ET.SubElement(
                tc,
                "failure",
                type="APP_REGRESSION",
                message=str(m.get("error") or "Same-origin HTTP 5xx application regression detected"),
            )
            fail.text = str(m.get("output") or f"Step {m.get('step_index')} ({m.get('target_property')}) triggered APP_REGRESSION.")
        elif cls == "survived":
            fail = ET.SubElement(tc, "failure", type="SURVIVED_MUTATION", message="Test passed after removing action")
            fail.text = f"Step {m.get('step_index')} ({m.get('target_property')}) survived ablation."
        elif cls == "errored":
            err = ET.SubElement(tc, "error", type="INFRA_ERROR", message=str(m.get("error") or "Infra/setup/timeout error"))
            err.text = str(m.get("output") or "")
        elif det == "KILLED_COUPLED":
            sys_out = ET.SubElement(tc, "system-out")
            sys_out.text = f"KILLED_COUPLED: Downstream locator/visibility timeout after step {m.get('step_index')} ({m.get('target_property')})."

    if coarse_app_reg:
        tc = ET.SubElement(suite, "testcase", classname="ablation.workflow", name="app_regression")
        fail = ET.SubElement(
            tc,
            "failure",
            type="APP_REGRESSION",
            message=str(report.get("failed_assertion_or_condition") or "Same-origin HTTP 5xx application regression detected"),
        )
        fail.text = str(report.get("output") or "APP_REGRESSION detected during workflow ablation.")

    for fl in flaky_specs:
        spec_name = fl.get("spec") if isinstance(fl, dict) else str(fl)
        tc = ET.SubElement(suite, "testcase", classname="ablation.baseline", name=f"flaky:{spec_name}")
        sys_out = ET.SubElement(tc, "system-out")
        sys_out.text = f"WARNING: Flaky baseline spec passed on retry ({fl})."

    return ET.tostring(testsuites, encoding="unicode", xml_declaration=True)


def render_sarif_json(report: dict[str, Any]) -> dict[str, Any]:
    """Render valid SARIF v2.1.0 dict for survived mutations, locator drift, network fatals, app regressions, and runtime bug findings."""
    from utils.runtime_bug_audit import RUNTIME_BUG_RULES, build_runtime_bug_sarif_results

    rules = [
        {
            "id": "ABLATION-SURVIVED-MUTATION",
            "shortDescription": {"text": "Test survived action ablation (assertion gap)."},
        },
        {
            "id": "ABLATION-LOCATOR-DRIFT",
            "shortDescription": {"text": "Locator drift detected during Playwright execution."},
        },
        {
            "id": "ABLATION-NETWORK-FATAL",
            "shortDescription": {"text": "Same-origin fatal HTTP error observed during workflow."},
        },
        {
            "id": "ABLATION-APP-REGRESSION",
            "shortDescription": {"text": "Same-origin HTTP 5xx application regression detected during workflow."},
        },
        *RUNTIME_BUG_RULES,
    ]

    results: list[dict[str, Any]] = []
    spec_uri = str(report.get("spec_path") or "playwright.spec.ts").replace("\\", "/")

    for m in (report.get("survived_mutations") or []):
        line_no = max(1, int(m.get("line_number") or 1))
        results.append(
            {
                "ruleId": "ABLATION-SURVIVED-MUTATION",
                "level": "error",
                "message": {
                    "text": (
                        f"Survived mutation {m.get('mutation_id')}: removing {m.get('action_kind')} "
                        f"on {m.get('target_property')} did not fail any assertion."
                    )
                },
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": spec_uri},
                            "region": {"startLine": line_no},
                        }
                    }
                ],
            }
        )

    triage = report.get("failure_triage") or {}
    if triage.get("category") == "locator_drift":
        results.append(
            {
                "ruleId": "ABLATION-LOCATOR-DRIFT",
                "level": "warning",
                "message": {"text": f"Locator drift detected: {triage.get('evidence_snippet', '')}"},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": spec_uri}}}],
            }
        )

    for nf in (report.get("network_fatal_errors") or []):
        results.append(
            {
                "ruleId": "ABLATION-NETWORK-FATAL",
                "level": "error",
                "message": {"text": f"Same-origin network fatal: {nf.get('method')} {nf.get('url')} ({nf.get('status')})"},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": spec_uri}}}],
            }
        )

    single_app_regs = [r for r in (report.get("single_action_results") or []) if _is_app_regression_entry(r)]
    for reg in single_app_regs:
        line_no = max(1, int(reg.get("line_number") or 1))
        results.append(
            {
                "ruleId": "ABLATION-APP-REGRESSION",
                "level": "error",
                "message": {
                    "text": (
                        f"Application regression {reg.get('mutation_id', '')}: same-origin 5xx during/after "
                        f"{reg.get('action_kind', 'action')} on {reg.get('target_property', 'page')}."
                    ).strip()
                },
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": spec_uri},
                            "region": {"startLine": line_no},
                        }
                    }
                ],
            }
        )
    if not single_app_regs and (
        int(report.get("app_regression_count") or 0) > 0
        or str(report.get("verdict") or "").upper() == "APP_REGRESSION"
        or triage.get("category") == "app_regression"
    ):
        detail = triage.get("evidence_snippet") or report.get("failed_assertion_or_condition") or "Same-origin HTTP 5xx regression detected."
        results.append(
            {
                "ruleId": "ABLATION-APP-REGRESSION",
                "level": "error",
                "message": {"text": f"Application regression detected: {detail}"},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": spec_uri}}}],
            }
        )

    bug_audit = report.get("runtime_bug_audit") or {}
    bug_findings = report.get("runtime_bug_findings") or (bug_audit.get("findings") if isinstance(bug_audit, dict) else None) or []
    results.extend(build_runtime_bug_sarif_results(bug_findings, spec_uri=spec_uri))

    return {
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "playwright-ablation-gate",
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }


def write_ci_reports(
    report: dict[str, Any],
    *,
    report_md: Path | str | None = None,
    report_junit: Path | str | None = None,
    report_sarif: Path | str | None = None,
) -> None:
    """Safely write any requested CI report artifacts."""
    if report_md:
        p = Path(report_md)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_markdown_summary(report), encoding="utf-8")
    if report_junit:
        p = Path(report_junit)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_junit_xml(report), encoding="utf-8")
    if report_sarif:
        p = Path(report_sarif)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(render_sarif_json(report), indent=2), encoding="utf-8")
