"""Deterministic Intent Step Cache with zero-LLM replay and targeted single-SubGoal healing."""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agents.explorer_v2.tao_runner import (
    ExecutedTAOStep,
    TAOAction,
    TAODecider,
    TAODeciderContext,
    TAOExecutionTrace,
    TAORunner,
    _bind_postcondition_evidence,
    _resolve_input_value,
)
from agents.explorer_v2.xray_observer import (
    PageTelemetryTracker,
    capture_xray_snapshot,
    compute_xray_diff,
)
from schemas.execution_plan import SubGoal, TestContract

_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[name="(.*)"\]$')
_ROLE_FILTER_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]$')
_BARE_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)$')
_ZONE_ROLE_SPEC_RE = re.compile(r'^zone=([a-z0-9_-]+)>>role=([a-z0-9_-]+)\[name="(.*)"\]$')
_FILTER_ROLE_NAME_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>role=([a-z0-9_-]+)\[name="(.*)"\](?:>>nth=(\d+))?$')
_FILTER_BARE_ROLE_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>role=([a-z0-9_-]+)(?:>>nth=(\d+))?$')
_FILTER_TEXT_SPEC_RE = re.compile(r'^role=([a-z0-9_-]+)\[filter="(.*)"\]>>text="(.*)"$')
_QUOTED_SPEC_RE = re.compile(r'^(testid|label|placeholder|title|text)="(.*)"$')


class CachedStepEntry(BaseModel):
    """Cached deterministic replay record for one executed UI/browser step."""

    model_config = ConfigDict(extra="forbid")

    subgoal_id: str
    step_index: int = Field(ge=1)
    intent: str
    action_kind: str
    resolved_locator: str | None = None
    element_role: str | None = None
    element_name: str | None = None
    element_zone: str | None = None
    element_name_source: str | None = None
    element_test_id: str | None = None
    element_test_id_attr: str | None = None
    element_css_fallback: str | None = None
    input_template: str | None = None
    secret_env_var: str | None = None
    runtime_var_name: str | None = None
    key: str | None = None
    url: str | None = None
    last_verified_at: str


class ContractStepCache(BaseModel):
    """Persisted `.qa-cache/<contract_id>.cache.json` document."""

    model_config = ConfigDict(extra="forbid")

    contract_id: str
    start_url: str
    updated_at: str
    steps: list[CachedStepEntry] = Field(default_factory=list)


class CacheReplayResult(BaseModel):
    """Structured return object from `replay_cached_contract`."""

    model_config = ConfigDict(extra="forbid")

    trace: TAOExecutionTrace
    cache_hits: int = 0
    cache_misses: int = 0
    llm_calls: int = 0
    healed_steps: int = 0
    cache_path: str = ""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_cache_path(contract_id: str, cache_dir: Path | str = Path(".qa-cache")) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_.-]+", "_", (contract_id or "contract").strip())
    return Path(cache_dir) / f"{safe_id}.cache.json"


def save_step_cache(trace: TAOExecutionTrace, cache_path: Path | str) -> ContractStepCache:
    """Persist verified steps from a passing `TAOExecutionTrace` to disk."""
    now = _utc_now_iso()
    intent_by_sg = {sg.id: sg.intent for sg in trace.contract.subgoals}
    entries = [
        CachedStepEntry(
            subgoal_id=st.subgoal_id,
            step_index=st.step_index,
            intent=intent_by_sg.get(st.subgoal_id, ""),
            action_kind=st.action,
            resolved_locator=st.locator_spec,
            element_role=st.element_role,
            element_name=st.element_name,
            element_zone=st.element_zone,
            element_name_source=st.element_name_source,
            element_test_id=st.element_test_id,
            element_test_id_attr=st.element_test_id_attr,
            element_css_fallback=st.element_css_fallback,
            input_template=st.input_template,
            secret_env_var=st.secret_env_var,
            runtime_var_name=st.runtime_var_name,
            key=st.key,
            url=st.url,
            last_verified_at=now,
        )
        for st in trace.steps
    ]
    doc = ContractStepCache(
        contract_id=trace.contract.contract_id,
        start_url=trace.contract.start_url,
        updated_at=now,
        steps=entries,
    )
    out = Path(cache_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
    return doc


def load_step_cache(cache_path: Path | str) -> ContractStepCache | None:
    """Load an existing `.qa-cache/<contract_id>.cache.json` if present and valid."""
    p = Path(cache_path)
    if not p.is_file():
        return None
    return ContractStepCache.model_validate(json.loads(p.read_text(encoding="utf-8")))


def _locator_from_cached_spec(page: Any, locator_spec: str) -> Any:
    spec = (locator_spec or "").strip()
    m_frn = _FILTER_ROLE_NAME_SPEC_RE.match(spec)
    if m_frn:
        loc = (
            page.get_by_role(m_frn.group(1))
            .filter(has_text=m_frn.group(2))
            .get_by_role(m_frn.group(3), name=m_frn.group(4), exact=True)
        )
        return loc.nth(int(m_frn.group(5))) if m_frn.group(5) is not None else loc
    m_fbr = _FILTER_BARE_ROLE_SPEC_RE.match(spec)
    if m_fbr:
        loc = page.get_by_role(m_fbr.group(1)).filter(has_text=m_fbr.group(2)).get_by_role(m_fbr.group(3))
        return loc.nth(int(m_fbr.group(4))) if m_fbr.group(4) is not None else loc
    m_ft = _FILTER_TEXT_SPEC_RE.match(spec)
    if m_ft:
        return page.get_by_role(m_ft.group(1)).filter(has_text=m_ft.group(2)).get_by_text(m_ft.group(3), exact=True)
    m_z = _ZONE_ROLE_SPEC_RE.match(spec)
    if m_z:
        return page.get_by_role(m_z.group(1)).get_by_role(m_z.group(2), name=m_z.group(3), exact=True)
    m_r = _ROLE_SPEC_RE.match(spec)
    if m_r:
        return page.get_by_role(m_r.group(1), name=m_r.group(2), exact=True)
    m_rf = _ROLE_FILTER_SPEC_RE.match(spec)
    if m_rf:
        return page.get_by_role(m_rf.group(1)).filter(has_text=m_rf.group(2))
    m_br = _BARE_ROLE_SPEC_RE.match(spec)
    if m_br:
        return page.get_by_role(m_br.group(1))
    m_q = _QUOTED_SPEC_RE.match(spec)
    if m_q:
        kind, val = m_q.group(1), m_q.group(2)
        if kind == "testid":
            return page.get_by_test_id(val)
        if kind == "label":
            return page.get_by_label(val, exact=True)
        if kind == "placeholder":
            return page.get_by_placeholder(val, exact=True)
        if kind == "title":
            return page.get_by_title(val, exact=True)
        if kind == "text":
            return page.get_by_text(val, exact=True)
    if spec.startswith("css="):
        return page.locator(spec[4:].strip())
    raise ValueError(f"Unsupported cached locator_spec: {locator_spec!r}")


async def _heal_single_subgoal_in_place(
    page: Any,
    sg: SubGoal,
    fallback_decider: TAODecider,
    *,
    env_values: dict[str, str],
    run_slug: str,
    runtime_vars: dict[str, dict[str, Any]],
    completed_summary: list[str],
    start_step_index: int,
    quiet_ms: int,
    settle_timeout_ms: int,
) -> tuple[bool, list[ExecutedTAOStep], int, str | None]:
    """Run TAO strictly for ONE broken SubGoal on the live page without restarting earlier SubGoals."""
    call_counter = {"n": 0}

    async def _counting_decider(ctx: TAODeciderContext) -> TAOAction:
        call_counter["n"] += 1
        res = fallback_decider(ctx)
        if hasattr(res, "__await__"):
            return await res
        return res

    # Build a single-SubGoal mini-contract with the current page URL (skipping initial goto by using TAORunner's loop)
    tracker = PageTelemetryTracker(page)
    healed_steps: list[ExecutedTAOStep] = []
    subgoal_responses = []
    actions_taken: list[str] = []
    last_diff = None
    last_tel = None
    recoverable_feedback = ""
    executed_count = 0
    step_idx = start_step_index

    try:
        from agents.explorer_v2.xray_observer import format_for_llm, resolve_xray_locator

        max_turns = sg.max_actions + 4
        for _ in range(max_turns):
            before = await capture_xray_snapshot(page)
            ctx = TAODeciderContext(
                subgoal=sg,
                snapshot=before,
                last_diff=last_diff,
                last_telemetry=last_tel,
                formatted_observation=format_for_llm(before, last_diff, last_tel),
                completed_subgoals=list(completed_summary),
                subgoal_actions_taken=list(actions_taken),
                step_in_subgoal=executed_count,
                remaining_actions=max(0, sg.max_actions - executed_count),
                recoverable_feedback=recoverable_feedback,
            )
            recoverable_feedback = ""
            decision = await _counting_decider(ctx)

            if decision.action == "subgoal_blocked":
                return False, healed_steps, call_counter["n"], decision.reason or "subgoal_blocked"

            if decision.action == "subgoal_done":
                missing: list[str] = []
                for pc in sg.postconditions:
                    ev = await _bind_postcondition_evidence(
                        page, pc, before, decision.evidence_node_ids, subgoal_responses, runtime_vars
                    )
                    if ev is not None:
                        pc.verified_evidence = ev
                    elif pc.required:
                        missing.append(pc.id)
                if not missing:
                    sg.status = "passed"
                    return True, healed_steps, call_counter["n"], None
                recoverable_feedback = f"Missing required postcondition evidence: {missing}"
                if executed_count >= sg.max_actions:
                    return False, healed_steps, call_counter["n"], recoverable_feedback
                continue

            if executed_count >= sg.max_actions:
                return False, healed_steps, call_counter["n"], f"Exceeded max_actions={sg.max_actions}"

            by_id = {el.node_id: el for el in before.elements}
            elem = None
            loc_spec = None
            sanitized_tpl = None
            secret_env = None
            rv_name = None

            if decision.action in ("click", "fill", "select"):
                if not decision.node_id or decision.node_id not in by_id:
                    recoverable_feedback = f"Node {decision.node_id!r} not visible."
                    continue
                elem = by_id[decision.node_id]
                loc, loc_spec = await resolve_xray_locator(page, elem)
                if decision.action == "click":
                    await loc.click()
                elif decision.action == "fill":
                    live_val, sanitized_tpl, secret_env, rv_name = _resolve_input_value(
                        decision.value or "",
                        env_values=env_values,
                        run_slug=run_slug,
                        runtime_vars=runtime_vars,
                    )
                    await loc.fill(live_val)
                elif decision.action == "select":
                    live_val, sanitized_tpl, secret_env, rv_name = _resolve_input_value(
                        decision.value or "",
                        env_values=env_values,
                        run_slug=run_slug,
                        runtime_vars=runtime_vars,
                    )
                    await loc.select_option(live_val)
            elif decision.action == "press":
                await page.keyboard.press(decision.key or "Enter")
            elif decision.action == "reload":
                await page.reload(wait_until="domcontentloaded")
            elif decision.action == "go_back":
                await page.go_back(wait_until="domcontentloaded")
            elif decision.action == "navigate":
                await page.goto(decision.url or "/", wait_until="domcontentloaded")

            await tracker.wait_for_settle(page, quiet_ms=quiet_ms, timeout_ms=settle_timeout_ms)
            after = await capture_xray_snapshot(page)
            tel = tracker.drain_step_telemetry()
            subgoal_responses.extend(tel.responses)
            last_diff = compute_xray_diff(before, after, tel)
            last_tel = tel
            executed_count += 1
            step_idx += 1
            healed_steps.append(
                ExecutedTAOStep(
                    step_index=step_idx,
                    subgoal_id=sg.id,
                    action=decision.action,
                    locator_spec=loc_spec,
                    element_role=elem.role if elem else None,
                    element_name=elem.name if elem else None,
                    element_zone=elem.zone if elem else None,
                    element_name_source=elem.name_source if elem else None,
                    element_test_id=elem.test_id if elem else None,
                    element_test_id_attr=elem.test_id_attr if elem else None,
                    element_css_fallback=elem.css_fallback if elem else None,
                    input_template=sanitized_tpl,
                    secret_env_var=secret_env,
                    runtime_var_name=rv_name,
                    key=decision.key if decision.action == "press" else None,
                    url=decision.url if decision.action == "navigate" else None,
                    before_url=before.url,
                    after_url=after.url,
                    has_meaningful_delta=last_diff.has_meaningful_delta,
                    telemetry_statuses=[
                        {"method": r.method, "path": r.path, "status": r.status} for r in tel.responses
                    ],
                )
            )
            actions_taken.append(f"#{executed_count} {decision.action}({loc_spec or ''})")
        return False, healed_steps, call_counter["n"], f"SubGoal {sg.id} heal exceeded turn budget"
    finally:
        tracker.detach()


async def replay_cached_contract(
    page: Any,
    contract: TestContract,
    cache_path: Path | str,
    fallback_decider: TAODecider,
    *,
    env_values: dict[str, str] | None = None,
    quiet_ms: int = 150,
    settle_timeout_ms: int = 4000,
) -> CacheReplayResult:
    """Replay a `TestContract` from `.qa-cache` with ZERO LLM calls on hit, healing ONLY broken SubGoals."""
    baseline = TestContract.from_dict(contract.to_yaml_dict(), validate=True)
    eff_env = dict(env_values) if env_values is not None else {}
    cache_doc = load_step_cache(cache_path)

    # Cold cache: run full TAORunner once and persist cache.
    if cache_doc is None:
        llm_counter = {"n": 0}

        async def _counting_cold_decider(ctx: TAODeciderContext) -> TAOAction:
            llm_counter["n"] += 1
            out = fallback_decider(ctx)
            if hasattr(out, "__await__"):
                return await out
            return out

        runner = TAORunner(
            decider=_counting_cold_decider,
            env_values=eff_env,
            quiet_ms=quiet_ms,
            settle_timeout_ms=settle_timeout_ms,
        )
        trace = await runner.run(page, baseline)
        if trace.all_passed:
            baseline.enforce_immutable_postconditions(trace.contract)
            save_step_cache(trace, cache_path)
        return CacheReplayResult(
            trace=trace,
            cache_hits=0,
            cache_misses=len(baseline.subgoals),
            llm_calls=llm_counter["n"],
            healed_steps=len(trace.steps) if trace.all_passed else 0,
            cache_path=str(cache_path),
        )

    # Warm cache: deterministic zero-LLM replay SubGoal by SubGoal, falling back ONLY on a cache miss!
    working = TestContract.from_dict(baseline.to_yaml_dict(), validate=True)
    cached_by_sg: dict[str, list[CachedStepEntry]] = {}
    for entry in cache_doc.steps:
        cached_by_sg.setdefault(entry.subgoal_id, []).append(entry)

    run_slug = f"{int(time.time() * 1000):x}"[-6:] + uuid.uuid4().hex[:4]
    runtime_vars: dict[str, dict[str, Any]] = {}
    executed_steps: list[ExecutedTAOStep] = []
    subgoal_statuses: dict[str, str] = {}
    completed_summary: list[str] = []

    cache_hits = 0
    cache_misses = 0
    llm_calls = 0
    healed_steps = 0
    global_step_idx = 0

    tracker = PageTelemetryTracker(page)
    try:
        await page.goto(working.start_url, wait_until="domcontentloaded")
        await tracker.wait_for_settle(page, quiet_ms=quiet_ms, timeout_ms=settle_timeout_ms)
        tracker.drain_step_telemetry()

        for sg in working.subgoals:
            sg_entries = cached_by_sg.get(sg.id) or []
            sg_responses = []
            sg_replayed_steps: list[ExecutedTAOStep] = []
            sg_cache_failed = False

            if not sg_entries:
                sg_cache_failed = True
            else:
                for entry in sg_entries:
                    before = await capture_xray_snapshot(page)
                    sanitized_tpl = entry.input_template
                    secret_env = entry.secret_env_var
                    rv_name = entry.runtime_var_name

                    if entry.action_kind in ("click", "fill", "select"):
                        if not entry.resolved_locator:
                            sg_cache_failed = True
                            break
                        try:
                            loc = _locator_from_cached_spec(page, entry.resolved_locator)
                            if await loc.count() != 1 or not await loc.is_visible():
                                sg_cache_failed = True
                                break
                            if entry.action_kind == "click":
                                await loc.click()
                            elif entry.action_kind == "fill":
                                live_val, sanitized_tpl, secret_env, rv_name = _resolve_input_value(
                                    entry.input_template or "",
                                    env_values=eff_env,
                                    run_slug=run_slug,
                                    runtime_vars=runtime_vars,
                                )
                                await loc.fill(live_val)
                            elif entry.action_kind == "select":
                                live_val, sanitized_tpl, secret_env, rv_name = _resolve_input_value(
                                    entry.input_template or "",
                                    env_values=eff_env,
                                    run_slug=run_slug,
                                    runtime_vars=runtime_vars,
                                )
                                await loc.select_option(live_val)
                        except Exception:
                            sg_cache_failed = True
                            break
                    elif entry.action_kind == "reload":
                        await page.reload(wait_until="domcontentloaded")
                    elif entry.action_kind == "go_back":
                        await page.go_back(wait_until="domcontentloaded")
                    elif entry.action_kind == "press":
                        await page.keyboard.press(entry.key or "Enter")
                    elif entry.action_kind == "navigate":
                        await page.goto(entry.url or "/", wait_until="domcontentloaded")

                    await tracker.wait_for_settle(page, quiet_ms=quiet_ms, timeout_ms=settle_timeout_ms)
                    after = await capture_xray_snapshot(page)
                    tel = tracker.drain_step_telemetry()
                    sg_responses.extend(tel.responses)
                    diff = compute_xray_diff(before, after, tel)
                    global_step_idx += 1
                    cache_hits += 1
                    sg_replayed_steps.append(
                        ExecutedTAOStep(
                            step_index=global_step_idx,
                            subgoal_id=sg.id,
                            action=entry.action_kind,
                            locator_spec=entry.resolved_locator,
                            element_role=entry.element_role,
                            element_name=entry.element_name,
                            element_zone=entry.element_zone,
                            element_name_source=entry.element_name_source,
                            element_test_id=entry.element_test_id,
                            element_test_id_attr=entry.element_test_id_attr,
                            element_css_fallback=entry.element_css_fallback,
                            input_template=sanitized_tpl,
                            secret_env_var=secret_env,
                            runtime_var_name=rv_name,
                            key=entry.key,
                            url=entry.url,
                            before_url=before.url,
                            after_url=after.url,
                            has_meaningful_delta=diff.has_meaningful_delta,
                            telemetry_statuses=[
                                {"method": r.method, "path": r.path, "status": r.status} for r in tel.responses
                            ],
                        )
                    )

            if not sg_cache_failed:
                # Bind postconditions on live page after zero-LLM cached replay
                settled_snap = await capture_xray_snapshot(page)
                missing_pcs: list[str] = []
                for pc in sg.postconditions:
                    ev = await _bind_postcondition_evidence(
                        page, pc, settled_snap, [], sg_responses, runtime_vars
                    )
                    if ev is not None:
                        pc.verified_evidence = ev
                    elif pc.required:
                        missing_pcs.append(pc.id)
                if missing_pcs:
                    sg_cache_failed = True
                else:
                    sg.status = "passed"
                    subgoal_statuses[sg.id] = "passed"
                    completed_summary.append(f"{sg.id} (passed): {sg.intent}")
                    executed_steps.extend(sg_replayed_steps)

            if sg_cache_failed:
                cache_misses += 1
                # Keep any steps already executed in this subgoal before the miss
                executed_steps.extend(sg_replayed_steps)
                ok, new_steps, sg_llm_calls, err = await _heal_single_subgoal_in_place(
                    page,
                    sg,
                    fallback_decider,
                    env_values=eff_env,
                    run_slug=run_slug,
                    runtime_vars=runtime_vars,
                    completed_summary=completed_summary,
                    start_step_index=global_step_idx,
                    quiet_ms=quiet_ms,
                    settle_timeout_ms=settle_timeout_ms,
                )
                llm_calls += sg_llm_calls
                healed_steps += len(new_steps)
                global_step_idx += len(new_steps)
                executed_steps.extend(new_steps)
                if not ok:
                    sg.status = "failed"
                    subgoal_statuses[sg.id] = "failed"
                    trace = TAOExecutionTrace(
                        contract=working,
                        steps=executed_steps,
                        runtime_vars=runtime_vars,
                        subgoal_statuses=subgoal_statuses,
                        all_passed=False,
                        failure_reason=f"Cache-miss heal failed on {sg.id}: {err}",
                    )
                    return CacheReplayResult(
                        trace=trace,
                        cache_hits=cache_hits,
                        cache_misses=cache_misses,
                        llm_calls=llm_calls,
                        healed_steps=healed_steps,
                        cache_path=str(cache_path),
                    )
                subgoal_statuses[sg.id] = "passed"
                completed_summary.append(f"{sg.id} (healed): {sg.intent}")

        baseline.enforce_immutable_postconditions(working)
        final_trace = TAOExecutionTrace(
            contract=working,
            steps=executed_steps,
            runtime_vars=runtime_vars,
            subgoal_statuses=subgoal_statuses,
            all_passed=True,
            failure_reason=None,
        )
        if cache_misses > 0:
            save_step_cache(final_trace, cache_path)
        return CacheReplayResult(
            trace=final_trace,
            cache_hits=cache_hits,
            cache_misses=cache_misses,
            llm_calls=llm_calls,
            healed_steps=healed_steps,
            cache_path=str(cache_path),
        )
    finally:
        tracker.detach()
