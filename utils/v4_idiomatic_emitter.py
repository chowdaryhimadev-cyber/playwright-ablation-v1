"""Idiomatic standalone Playwright TypeScript emitter for v4 TAOExecutionTrace.

Emits clean, human-readable `test.step(...)` Playwright specs directly from live-verified
`TAOExecutionTrace` (zero opaque Page Object boilerplate), with genuine `page.waitForResponse(...)`
assertions for `network_status` postconditions and per-SubGoal assertion deduplication.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agents.explorer_v2.tao_runner import ExecutedTAOStep, TAOExecutionTrace
from schemas.execution_plan import Postcondition

REPO_ROOT = Path(__file__).resolve().parents[1]

_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[name="(.*)"\]$')
_ROLE_FILTER_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\](?:>>nth=(\d+))?$')
_BARE_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)$')
_ZONE_ROLE_SPEC_RE = re.compile(r'^zone=([a-z0-9_-]+)>>role=([a-z0-9_-]+)\[name="(.*)"\]$')
_ZONE_TEXT_SPEC_RE = re.compile(r'^zone=([a-z0-9_-]+)>>text="(.*)"(?:>>nth=(\d+))?$')
_FILTER_ROLE_NAME_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>role=([a-z0-9_-]+)\[name="(.*)"\](?:>>nth=(\d+))?$')
_FILTER_BARE_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>role=([a-z0-9_-]+)(?:>>nth=(\d+))?$')
_FILTER_TEXT_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>text="(.*)"$')
_QUOTED_SPEC_RE = re.compile(r'^(testid|label|placeholder|title|text|text_substr)="(.*)"(?:>>nth=(\d+))?$')


def _sanitize_module_name(raw: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (raw or "").strip().lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "mod_" + (s or "workflow")
    return s[:48]


def _ts_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _ts_locator_expr(locator_spec: str) -> str:
    """Convert a live-verified `locator_spec` into a clean native Playwright TypeScript expression."""
    spec = (locator_spec or "").strip()

    m_frn = _FILTER_ROLE_NAME_SPEC_RE.match(spec)
    if m_frn:
        c_role, c_text, role, name, nth_s = m_frn.group(1), m_frn.group(2), m_frn.group(3), m_frn.group(4), m_frn.group(5)
        expr = (
            f"page.getByRole({_ts_str(c_role)}).filter({{ hasText: {_ts_str(c_text)} }})"
            f".getByRole({_ts_str(role)}, {{ name: {_ts_str(name)}, exact: true }})"
        )
        return f"{expr}.nth({int(nth_s)})" if nth_s is not None else expr

    m_fbr = _FILTER_BARE_ROLE_SPEC_RE.match(spec)
    if m_fbr:
        c_role, c_text, role, nth_s = m_fbr.group(1), m_fbr.group(2), m_fbr.group(3), m_fbr.group(4)
        expr = f"page.getByRole({_ts_str(c_role)}).filter({{ hasText: {_ts_str(c_text)} }}).getByRole({_ts_str(role)})"
        return f"{expr}.nth({int(nth_s)})" if nth_s is not None else expr

    m_ft = _FILTER_TEXT_SPEC_RE.match(spec)
    if m_ft:
        c_role, c_text, txt = m_ft.group(1), m_ft.group(2), m_ft.group(3)
        return (
            f"page.getByRole({_ts_str(c_role)}).filter({{ hasText: {_ts_str(c_text)} }})"
            f".getByText({_ts_str(txt)}, {{ exact: true }})"
        )

    m_z = _ZONE_ROLE_SPEC_RE.match(spec)
    if m_z:
        z_role, role, name = m_z.group(1), m_z.group(2), m_z.group(3)
        return f"page.getByRole({_ts_str(z_role)}).getByRole({_ts_str(role)}, {{ name: {_ts_str(name)}, exact: true }})"

    m_zt = _ZONE_TEXT_SPEC_RE.match(spec)
    if m_zt:
        z_role, txt, nth_s = m_zt.group(1), m_zt.group(2), m_zt.group(3)
        expr = f"page.getByRole({_ts_str(z_role)}).getByText({_ts_str(txt)}, {{ exact: true }})"
        return f"{expr}.nth({int(nth_s)})" if nth_s is not None else expr

    m_r = _ROLE_SPEC_RE.match(spec)
    if m_r:
        role, name = m_r.group(1), m_r.group(2)
        return f"page.getByRole({_ts_str(role)}, {{ name: {_ts_str(name)}, exact: true }})"

    m_r_nth = re.match(r'^role=([a-zA-Z0-9_-]+)\[name="((?:[^"\\]|\\.)*)"\]>>nth=(\d+)$', spec)
    if m_r_nth:
        role, name, nth_s = m_r_nth.group(1), m_r_nth.group(2), m_r_nth.group(3)
        return f"page.getByRole({_ts_str(role)}, {{ name: {_ts_str(name)}, exact: true }}).nth({int(nth_s)})"

    m_rf = _ROLE_FILTER_SPEC_RE.match(spec)
    if m_rf:
        role, txt, nth_s = m_rf.group(1), m_rf.group(2), m_rf.group(3)
        expr = f"page.getByRole({_ts_str(role)}).filter({{ hasText: {_ts_str(txt)} }})"
        return f"{expr}.nth({int(nth_s)})" if nth_s is not None else expr

    m_br = _BARE_ROLE_SPEC_RE.match(spec)
    if m_br:
        return f"page.getByRole({_ts_str(m_br.group(1))})"

    m_q = _QUOTED_SPEC_RE.match(spec)
    if m_q:
        kind, val, nth_s = m_q.group(1), m_q.group(2), m_q.group(3)
        suffix = f".nth({int(nth_s)})" if nth_s is not None else ""
        if kind == "testid":
            return f"page.getByTestId({_ts_str(val)}){suffix}"
        if kind == "label":
            return f"page.getByLabel({_ts_str(val)}, {{ exact: true }}){suffix}"
        if kind == "placeholder":
            return f"page.getByPlaceholder({_ts_str(val)}, {{ exact: true }}){suffix}"
        if kind == "title":
            return f"page.getByTitle({_ts_str(val)}, {{ exact: true }}){suffix}"
        if kind == "text":
            return f"page.getByText({_ts_str(val)}, {{ exact: true }}){suffix}"
        if kind == "text_substr":
            return f"page.getByText({_ts_str(val)}){suffix}"

    if spec.startswith("css="):
        css_sel = spec[4:].strip()
        return f"page.locator({_ts_str(css_sel)})"

    raise ValueError(f"Unsupported live locator_spec format: {locator_spec!r}")


def _build_anchored_url_regex_literal(url: str, runtime_vars: dict[str, dict[str, Any]]) -> str:
    parsed = urlsplit(url)
    path = parsed.path or "/"
    if path == "/":
        return r"/^https?:\/\/[^\/]+\/?$/i"
    obs_slug = str((runtime_vars.get("unique_slug") or {}).get("observed_value") or "")
    prefix = str((runtime_vars.get("unique_slug") or {}).get("prefix") or "")
    escaped_segs: list[str] = []
    for seg in path.strip("/").split("/"):
        if obs_slug and seg.lower() == obs_slug.lower() and prefix:
            escaped_segs.append(re.escape(prefix).replace("/", r"\/") + r"[a-z0-9_-]+")
        elif seg.isdigit():
            escaped_segs.append(r"\d+")
        else:
            escaped_segs.append(re.escape(seg).replace("/", r"\/"))
    joined = r"\/".join(escaped_segs)
    return rf"/\/{joined}(?:\/|\?|#|$)/i"


def _step_action_expr(step: ExecutedTAOStep) -> str:
    """Return the Playwright Promise expression (without leading `await`) for a single step."""
    if step.action == "reload":
        return "page.reload({ waitUntil: 'domcontentloaded' })"
    if step.action == "go_back":
        return "page.goBack({ waitUntil: 'domcontentloaded' })"
    if step.action == "press":
        return f"page.keyboard.press({_ts_str(step.key or 'Enter')})"
    if step.action == "click_xy":
        return "page.keyboard.press('Escape')"
    if step.action == "navigate":
        return f"page.goto({_ts_str(step.url or '/')}, {{ waitUntil: 'domcontentloaded' }})"

    loc_expr = _ts_locator_expr(step.locator_spec or "")
    if step.action == "click":
        return f"{loc_expr}.click()"
    if step.action == "fill":
        if step.secret_env_var:
            val_expr = f"process.env.{step.secret_env_var} || ''"
        elif step.runtime_var_name:
            val_expr = step.runtime_var_name
        else:
            val_expr = _ts_str(step.input_template or "")
        return f"{loc_expr}.fill({val_expr})"
    if step.action == "select":
        val_expr = step.runtime_var_name if step.runtime_var_name else _ts_str(step.input_template or "")
        return f"{loc_expr}.selectOption({val_expr})"
    raise ValueError(f"Unsupported step action: {step.action!r}")


def _find_network_trigger_index(sg_steps: list[ExecutedTAOStep], pc: Postcondition) -> int | None:
    """Identify which step in a SubGoal triggered the observed `network_status` response."""
    ev = pc.verified_evidence or {}
    method = str(ev.get("method") or "").upper()
    path = str(ev.get("path") or "")
    status = ev.get("status")
    for idx in range(len(sg_steps) - 1, -1, -1):
        for tel in sg_steps[idx].telemetry_statuses:
            if (
                str(tel.get("method") or "").upper() == method
                and str(tel.get("path") or "") == path
                and (status is None or int(tel.get("status") or 0) == int(status))
            ):
                return idx
    for idx in range(len(sg_steps) - 1, -1, -1):
        if sg_steps[idx].action in ("click", "press"):
            return idx
    return len(sg_steps) - 1 if sg_steps else None


def _build_dom_assertion_spec(
    pc: Postcondition,
    runtime_vars: dict[str, dict[str, Any]],
) -> tuple[tuple[str, str, str], str]:
    """Return `(dedup_key, ts_expect_statement)` for a non-network postcondition."""
    ev = pc.verified_evidence or {}
    if pc.kind == "url_matches" and not ev.get("in_page_drawer_fallback"):
        rx = _build_anchored_url_regex_literal(str(ev.get("url") or "/"), runtime_vars)
        return ("toHaveURL", "page", rx), f"await expect(page).toHaveURL({rx});"

    loc_spec = str(ev.get("locator_spec") or "").strip()
    if not loc_spec:
        rx = _build_anchored_url_regex_literal(str(ev.get("url") or "/"), runtime_vars)
        return ("toHaveURL", "page", rx), f"await expect(page).toHaveURL({rx});"

    matched_rv = next(
        (
            rv
            for rv in runtime_vars.values()
            if str(rv.get("observed_value") or "").strip()
            and (
                str(rv.get("observed_value")).lower() in loc_spec.lower()
                or str(rv.get("observed_value")).lower() in str(ev.get("observed_text") or "").lower()
            )
        ),
        None,
    )
    if matched_rv is not None:
        prefix = str(matched_rv.get("prefix") or "").strip()
        obs_slug = str(matched_rv.get("observed_value") or "").strip()
        var_nm = str(matched_rv.get("var_name") or "uniqueSlugVal")
        if obs_slug and obs_slug.lower() in loc_spec.lower() and prefix:
            role_for_dyn = str(ev.get("role") or "heading")
            rx_prefix = re.escape(prefix).replace("/", r"\/")
            loc_expr = f"page.getByRole({_ts_str(role_for_dyn)}, {{ name: /^{rx_prefix}/i }})"
        else:
            loc_expr = _ts_locator_expr(loc_spec)
        if ev.get("assertion_kind") == "value":
            return ("toHaveValue", loc_expr, var_nm), f"await expect({loc_expr}).toHaveValue({var_nm});"
        return ("toContainText", loc_expr, var_nm), f"await expect({loc_expr}).toContainText({var_nm});"

    loc_expr = _ts_locator_expr(loc_spec)
    env_var = str(ev.get("env_var") or "").strip()
    if env_var:
        env_expr = f"process.env.{env_var} || ''"
        if ev.get("assertion_kind") == "value":
            return ("toHaveValue", loc_expr, env_expr), f"await expect({loc_expr}).toHaveValue({env_expr});"
        return ("toContainText", loc_expr, env_expr), f"await expect({loc_expr}).toContainText({env_expr});"

    if ev.get("assertion_kind") == "value":
        obs_val = str(ev.get("observed_value") or ev.get("observed_text") or "").strip()
        return ("toHaveValue", loc_expr, obs_val), f"await expect({loc_expr}).toHaveValue({_ts_str(obs_val)});"

    states = ev.get("states") or {}
    if pc.kind == "element_state" and isinstance(states.get("checked"), bool):
        matcher = "toBeChecked" if states["checked"] else "not.toBeChecked"
        return (matcher, loc_expr, ""), f"await expect({loc_expr}).{matcher}();"

    obs_text = str(ev.get("observed_text") or "").strip()
    ev_role = str(ev.get("role") or "").lower()
    ev_src = str(ev.get("name_source") or "").lower()
    is_form_or_synthetic_name = (
        ev_role in ("combobox", "listbox", "textbox", "searchbox", "spinbutton", "checkbox", "radio", "switch")
        or ev_src in ("attr", "icon_class", "tooltip", "placeholder", "none")
    )
    if obs_text and not is_form_or_synthetic_name:
        if ev_src == "aria":
            return (
                ("toHaveAccessibleName", loc_expr, obs_text),
                f"await expect({loc_expr}).toHaveAccessibleName({_ts_str(obs_text)});",
            )
        return ("toContainText", loc_expr, obs_text), f"await expect({loc_expr}).toContainText({_ts_str(obs_text)});"

    return ("toBeVisible", loc_expr, ""), f"await expect({loc_expr}).toBeVisible();"


def emit_idiomatic_spec(
    trace: TAOExecutionTrace,
    *,
    storage_state_path: Path | str | None = None,
) -> str:
    """Emit standalone, human-readable Playwright TypeScript using `test.step(...)` blocks."""
    if not trace.all_passed:
        raise ValueError(f"Cannot emit idiomatic spec from failed trace: {trace.failure_reason}")
    contract = trace.contract.validate_contract()

    parsed_start = urlsplit(contract.start_url)
    route_path = parsed_start.path or "/"
    if parsed_start.query:
        route_path = f"{route_path}?{parsed_start.query}"

    lines: list[str] = [
        "import { test, expect } from '@playwright/test';",
        "",
    ]
    if storage_state_path is not None and str(storage_state_path).strip():
        raw_sp = Path(storage_state_path).resolve()
        try:
            rel_sp = raw_sp.relative_to(REPO_ROOT.resolve()).as_posix()
        except ValueError:
            rel_sp = raw_sp.as_posix()
        lines.extend(
            [
                f"test.use({{ storageState: process.env.PW_STORAGE_STATE || {_ts_str(rel_sp)} }});",
                "",
            ]
        )
    lines.append(f"test({_ts_str(f'{contract.contract_id}: {contract.title}')}, async ({{ page }}) => {{")

    if trace.runtime_vars:
        lines.append(
            "  const runId = process.env.ABLATION_RUN_ID || `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;"
        )
        for rv in trace.runtime_vars.values():
            var_nm = str(rv["var_name"])
            prefix = str(rv.get("prefix") or "qa")
            lines.append(f"  const {var_nm} = `{prefix}-${{runId}}`;")

    if storage_state_path is None or not str(storage_state_path).strip():
        lines.extend(
            [
                "  // Pre-run ephemeral clean-state reset (zero cross-run pollution)",
                "  if (!process.env.PW_STORAGE_STATE && !process.env.PLAYWRIGHT_STORAGE_STATE && !process.env.AUTH_STATE_PATH) {",
                "    await page.addInitScript(() => { try { window.localStorage.clear(); window.sessionStorage.clear(); } catch (_) {} });",
                "    await page.context().clearCookies();",
                "  }",
            ]
        )
    lines.extend(
        [
            f"  await page.goto({_ts_str(route_path)});",
            "",
        ]
    )

    steps_by_sg: dict[str, list[ExecutedTAOStep]] = {}
    for st in trace.steps:
        steps_by_sg.setdefault(st.subgoal_id, []).append(st)

    previously_filled_locators: set[str] = set()
    for sg in contract.subgoals:
        raw_sg_steps = steps_by_sg.get(sg.id) or []
        # Prune failed zero-delta exploration clicks (e.g. blocked submit while required field was empty),
        # fills overwritten on the exact same locator BEFORE any intermediate state-mutating action,
        # and trailing post-submit duplicate re-fills of an already-submitted (locator, value) with no subsequent submit.
        sg_steps: list[ExecutedTAOStep] = []
        for idx_s, st in enumerate(raw_sg_steps):
            if st.action == "scroll":
                continue
            if st.action == "click" and not st.has_meaningful_delta:
                continue
            if st.action == "fill" and st.locator_spec:
                overwritten_before_action = False
                for later in raw_sg_steps[idx_s + 1 :]:
                    if later.action == "scroll" or (later.action == "click" and not later.has_meaningful_delta):
                        continue
                    if later.action == "fill" and later.locator_spec == st.locator_spec:
                        overwritten_before_action = True
                        break
                    if later.action != "fill":
                        break
                if overwritten_before_action:
                    continue
                prior_effective = [
                    prev
                    for prev in raw_sg_steps[:idx_s]
                    if prev.action != "scroll" and not (prev.action == "click" and not prev.has_meaningful_delta)
                ]
                later_effective = [
                    lat
                    for lat in raw_sg_steps[idx_s + 1 :]
                    if lat.action != "scroll" and not (lat.action == "click" and not lat.has_meaningful_delta)
                ]
                has_later_submit = any(lat.action in ("click", "press", "select") for lat in later_effective)
                already_submitted_same_fill = False
                if not has_later_submit:
                    seen_same_fill = False
                    for prev in prior_effective:
                        if (
                            prev.action == "fill"
                            and prev.locator_spec == st.locator_spec
                            and prev.input_template == st.input_template
                            and prev.secret_env_var == st.secret_env_var
                        ):
                            seen_same_fill = True
                        elif seen_same_fill and prev.action in ("click", "press"):
                            already_submitted_same_fill = True
                            break
                if already_submitted_same_fill:
                    continue
            sg_steps.append(st)
        step_title = f"{sg.id}: {sg.intent}"
        lines.append(f"  await test.step({_ts_str(step_title)}, async () => {{")

        # Map any network_status postcondition with observed method/path/status to its triggering step.
        net_pcs_by_step: dict[int, list[Postcondition]] = {}
        handled_net_pc_ids: set[str] = set()
        for pc in sg.postconditions:
            ev = pc.verified_evidence or {}
            if pc.kind == "network_status" and ev.get("method") and ev.get("path") and ev.get("status") is not None:
                trig_idx = _find_network_trigger_index(sg_steps, pc)
                if trig_idx is not None:
                    net_pcs_by_step.setdefault(trig_idx, []).append(pc)
                    handled_net_pc_ids.add(pc.id)

        for idx, st in enumerate(sg_steps):
            action_expr = _step_action_expr(st)
            if st.action == "click" and st.locator_spec:
                lines.append(f"    await expect({_ts_locator_expr(st.locator_spec)}).toBeVisible();")
            # SPA tab-switch readiness guard: when filling an input after an earlier click in this SubGoal
            # (or reusing an input locator already filled in a prior SubGoal), wait for the newly mounted
            # form's distinct submit button to become visible BEFORE filling so fast replay never types into
            # an outgoing SPA tab's input.
            if st.action == "fill" and st.locator_spec:
                prior_click_locs = {
                    prev.locator_spec
                    for prev in sg_steps[:idx]
                    if prev.action == "click" and prev.locator_spec
                }
                if prior_click_locs or st.locator_spec in previously_filled_locators:
                    next_submit_loc = next(
                        (
                            lat.locator_spec
                            for lat in sg_steps[idx + 1 :]
                            if lat.action == "click"
                            and lat.locator_spec
                            and lat.locator_spec not in prior_click_locs
                        ),
                        None,
                    )
                    if next_submit_loc:
                        lines.append(f"    await expect({_ts_locator_expr(next_submit_loc)}).toBeVisible();")
                previously_filled_locators.add(st.locator_spec)
            if getattr(st, "dialogs_handled", None):
                lines.append('    page.once("dialog", (dialog) => { void dialog.accept(); });')
            attached_net_pcs = net_pcs_by_step.get(idx) or []
            if attached_net_pcs:
                # Wrap the triggering action in Promise.all([page.waitForResponse(...), trigger])
                resp_vars: list[str] = []
                wait_exprs: list[str] = []
                for npc in attached_net_pcs:
                    ev = npc.verified_evidence or {}
                    var_suffix = re.sub(r"[^a-zA-Z0-9]", "", npc.id)
                    rvar = f"apiResponse{var_suffix}"
                    resp_vars.append(rvar)
                    method_str = _ts_str(str(ev["method"]).upper())
                    path_str = _ts_str(str(ev["path"]))
                    wait_exprs.append(
                        f"page.waitForResponse((res) => res.request().method() === {method_str} && res.url().includes({path_str}))"
                    )
                destruct = ", ".join(resp_vars)
                lines.append(f"    const [{destruct}] = await Promise.all([")
                for wexpr in wait_exprs:
                    lines.append(f"      {wexpr},")
                lines.append(f"      {action_expr},")
                lines.append("    ]);")
                for npc, rvar in zip(attached_net_pcs, resp_vars):
                    status_code = int((npc.verified_evidence or {})["status"])
                    lines.append(f"    // [{npc.id}] {npc.description}")
                    lines.append(f"    expect({rvar}.status()).toBe({status_code});")
            else:
                lines.append(f"    await {action_expr};")

        # Emit remaining (non-network) postconditions with per-SubGoal deduplication while preserving all [PC-x] tags.
        emitted_dom: list[tuple[tuple[str, str, str], list[str], str]] = []
        dedup_index: dict[tuple[str, str, str], int] = {}
        for pc in sg.postconditions:
            if pc.id in handled_net_pc_ids:
                continue
            if not pc.verified_evidence and not pc.required:
                continue
            dedup_key, expect_line = _build_dom_assertion_spec(pc, trace.runtime_vars)
            comment = f"// [{pc.id}] {pc.description}"
            if dedup_key in dedup_index:
                emitted_dom[dedup_index[dedup_key]][1].append(comment)
            else:
                dedup_index[dedup_key] = len(emitted_dom)
                emitted_dom.append((dedup_key, [comment], expect_line))

        for _, comments, expect_line in emitted_dom:
            for c in comments:
                lines.append(f"    {c}")
            lines.append(f"    {expect_line}")

        lines.append("  });")

    lines.append("});")
    lines.append("")
    return "\n".join(lines)


def validate_spec_with_single_ast_gate(spec_path: Path) -> dict[str, Any]:
    """Validate a generated `.spec.ts` using the single source of truth: standalone `playwright-ablation-gate --ast-only --json`."""
    from validators.standalone_ablation_gate import resolve_standalone_gate_cli

    gate_cli = resolve_standalone_gate_cli()
    ast_proc = subprocess.run(
        ["node", str(gate_cli), str(spec_path), "--ast-only", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    passed = ast_proc.returncode == 0
    try:
        raw_out = (ast_proc.stdout or "").strip()
        j_start = raw_out.find("{")
        if j_start >= 0:
            parsed = json.loads(raw_out[j_start:])
            files = parsed.get("files") or []
            if files:
                ast_obj = files[0].get("ast") or {}
                violations = list(ast_obj.get("violations") or [])
                warnings = list(ast_obj.get("warnings") or [])
                passed = bool(ast_obj.get("passed", passed))
    except Exception:
        pass
    return {
        "passed": passed,
        "returncode": ast_proc.returncode,
        "gate": "playwright-ablation-gate",
        "violations": violations,
        "warnings": warnings,
        "stdout": ast_proc.stdout.strip(),
        "stderr": ast_proc.stderr.strip(),
    }


def emit_and_validate_v4_idiomatic(
    trace: TAOExecutionTrace,
    output_dir: Path,
    *,
    storage_state_path: Path | str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Write standalone idiomatic `.spec.ts` and validate via the single AST gate (`playwright-ablation-gate --ast-only`)."""
    output_dir = Path(output_dir).resolve()
    tests_dir = output_dir / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)

    module_name = _sanitize_module_name(trace.contract.contract_id or "workflow")
    spec_path = tests_dir / f"{module_name}.spec.ts"
    spec_code = emit_idiomatic_spec(trace, storage_state_path=storage_state_path)
    spec_path.write_text(spec_code, encoding="utf-8")

    ast_report = validate_spec_with_single_ast_gate(spec_path)
    return spec_path, ast_report
