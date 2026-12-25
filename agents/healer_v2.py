import json
import asyncio
import re
import subprocess
from pathlib import Path
from pydantic import BaseModel
from typing import List
from logger import StructuredLogger

log = StructuredLogger("Healer")

OUTPUT_DIR = Path("output")
TESTS_DIR = OUTPUT_DIR / "tests"
PAGES_DIR = OUTPUT_DIR / "pages"
TEMP_DIR = OUTPUT_DIR / ".temp"

class HealerResult(BaseModel):
    healed: List[str]
    fixmed: List[str]
    unresolved: List[str]

def _extract_expect_lines(spec_code: str) -> list[str]:
    return [
        re.sub(r"\s+", " ", ln).strip()
        for ln in (spec_code or "").splitlines()
        if "expect(" in ln and not ln.strip().startswith("//")
    ]


def load_failure_dom_snapshot(search_root: Path | str | None) -> dict | None:
    """Load the most recent `failure_dom_snapshot.json` captured by `_qa/failure_observation.ts`."""
    if not search_root:
        return None
    root = Path(search_root)
    if root.is_file() and root.name == "failure_dom_snapshot.json":
        try:
            return json.loads(root.read_text(encoding="utf-8"))
        except Exception:
            return None
    if not root.exists():
        return None
    cands = sorted(root.rglob("failure_dom_snapshot.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in cands:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return None


_TAG_PREFIXED_CSS_RE = re.compile(
    r"locator\(\s*['\"](?:[a-zA-Z*][a-zA-Z0-9_-]*(?:\[|#|:not\()|[^'\"]*:not\()",
    re.I,
)


def is_non_locator_matcher_error(error_trace: str) -> tuple[bool, str]:
    """Detect Playwright failures where the locator ALREADY resolved cleanly to an element
    and failed on an illegal/mismatched matcher (e.g., `toContainText` receiving `""` on a
    textbox/textarea/input/select) so ActiveHealer bails cleanly instead of rewriting a working locator."""
    err = str(error_trace or "")
    if not err:
        return False, ""
    low = err.lower()
    if "strict mode violation" in low or "element(s) not found" in low or "resolved to 0 elements" in low:
        return False, ""
    if ("tocontaintext" in low or "tohavetext" in low) and 'received string:    ""' in low.replace("  ", " ").replace("  ", " "):
        if any(tok in low for tok in ("textbox", "textarea", "input", "combobox", "select", "searchbox", "spinbutton")):
            return True, "Non-locator matcher error: toContainText/toHaveText received empty string on form control (locator already resolved)"
    if ("tocontaintext" in low or "tohavetext" in low) and re.search(r'received\s+string:\s*""', err, re.I):
        if any(tok in low for tok in ("textbox", "textarea", "input", "combobox", "select", "searchbox", "spinbutton")):
            return True, "Non-locator matcher error: toContainText/toHaveText received empty string on form control (locator already resolved)"
    return False, ""


def validate_healer_locator_repair(
    *,
    before_spec: str,
    after_spec: str | None,
    before_pom: str,
    after_pom: str,
    failure_dom: dict | None = None,
) -> tuple[bool, str]:
    """Strict grounding & anti-cheat guard for ActiveHealer locator repairs:
    1. Hard-forbid deleting, weakening, or rewriting `expect(...)` assertions during locator repair.
    2. Hard-forbid raw CSS `:not(...)` exclusions and tag-prefixed CSS selectors (`textarea[name="..."]`, `input[id="..."]`, `*:not(...)`).
    3. When `failure_dom_snapshot.json` is present, verify any newly introduced `getByLabel(...)`,
       `#id`, or `[name="..."]` selector actually exists in the captured failure DOM.
    """
    if after_spec is not None and _extract_expect_lines(after_spec) != _extract_expect_lines(before_spec):
        return False, "ActiveHealer locator repair is forbidden from modifying, deleting, or weakening expect(...) assertions"

    before_lines = set((before_pom or "").splitlines())
    added_pom = "\n".join(ln for ln in (after_pom or "").splitlines() if ln not in before_lines)
    m_bad_css = _TAG_PREFIXED_CSS_RE.search(added_pom)
    if m_bad_css:
        return False, f"Forbidden raw/tag-prefixed CSS or :not(...) selector in ActiveHealer repair: {m_bad_css.group(0)!r}"

    if isinstance(failure_dom, dict) and isinstance(failure_dom.get("interactive"), list):
        elements = [e for e in failure_dom["interactive"] if isinstance(e, dict)]
        known_names = {str(e.get("name") or "").strip().lower() for e in elements if e.get("name")}
        known_ids = {str(e.get("id") or "").strip() for e in elements if e.get("id")}
        known_name_attrs = {str(e.get("nameAttr") or "").strip() for e in elements if e.get("nameAttr")}
        known_tids = {str(e.get("dataTestId") or "").strip() for e in elements if e.get("dataTestId")}

        for m in re.finditer(r"getByLabel\(\s*['\"]([^'\"]+)['\"]", added_pom):
            lbl = m.group(1).strip().lower()
            if lbl and lbl not in known_names:
                return False, f"Ungrounded getByLabel({m.group(1)!r}) not present in failure_dom_snapshot.json"
        for m in re.finditer(r"locator\(\s*['\"]#([A-Za-z0-9_-]+)['\"]", added_pom):
            if m.group(1) not in known_ids:
                return False, f"Ungrounded #id selector '#{m.group(1)}' not present in failure_dom_snapshot.json"
        for m in re.finditer(r"locator\(\s*['\"]\[name=['\"]([^'\"]+)['\"]\]['\"]", added_pom):
            if m.group(1) not in known_name_attrs:
                return False, f"Ungrounded [name={m.group(1)!r}] selector not present in failure_dom_snapshot.json"
        for m in re.finditer(r"getByTestId\(\s*['\"]([^'\"]+)['\"]", added_pom):
            if m.group(1) not in known_tids:
                return False, f"Ungrounded getByTestId({m.group(1)!r}) not present in failure_dom_snapshot.json"

    return True, "ok"


def validate_tightened_spec_grounding(
    *,
    before_spec: str,
    after_spec: str,
    recorded_control_states: list[dict] | None = None,
    recorded_dom_text: str = "",
    aria_snapshot: str = "",
) -> tuple[bool, str]:
    """Reject ablation-tightener proposals that invent expected values (e.g. toHaveValue(''))
    not backed by real recorded post-action control states or DOM text."""
    before_expects = set(_extract_expect_lines(before_spec))
    added_expects = [ln for ln in _extract_expect_lines(after_spec) if ln not in before_expects]
    if not added_expects:
        return False, "Tightener added zero new expect(...) assertions"

    recorded_vals: set[str] = set()
    if isinstance(recorded_control_states, list):
        for cs in recorded_control_states:
            if isinstance(cs, dict) and cs.get("dom_value") is not None:
                recorded_vals.add(str(cs.get("dom_value")).strip())

    dom_blob = re.sub(r"\s+", " ", f"{recorded_dom_text or ''} {aria_snapshot or ''}").lower()
    for ln in added_expects:
        m_val = re.search(r"\.toHaveValue\(\s*['\"]([^'\"]*)['\"]\s*\)", ln)
        if m_val:
            expected_v = m_val.group(1).strip()
            if recorded_control_states is not None:
                if expected_v not in recorded_vals:
                    return False, f"Ungrounded tightened assertion toHaveValue({expected_v!r}) not in recorded post-action control values {sorted(recorded_vals)!r}"
            elif expected_v == "":
                return False, "Refusing ungrounded invented toHaveValue('') without recorded empty control state"
        m_txt = re.search(r"\.(?:toContainText|toHaveText)\(\s*['\"]([^'\"]*)['\"]\s*\)", ln)
        if m_txt:
            expected_t = m_txt.group(1).strip()
            if not expected_t:
                return False, "Refusing empty text assertion in ablation tightener"
            if dom_blob and expected_t.lower() not in dom_blob:
                return False, f"Ungrounded tightened text assertion {expected_t!r} not in recorded DOM/ARIA snapshot"
    return True, "ok"


class ActiveHealer:
    def __init__(self, stream=None, base_url=None):
        self.stream = stream
        self.base_url = base_url
        self.report_path = Path("output/diagnostics/report.json")
        
    async def on_event(self, event):
        from engine.event import Observation
        if isinstance(event, Observation) and event.observation_type == "audit_failure":
            payload = json.loads(event.content)
            await self.heal(payload)

    async def heal(self, payload: dict) -> HealerResult:
        result = HealerResult(healed=[], fixmed=[], unresolved=[])
        module = payload.get("module")
        failing_tests = payload.get("failing_tests", [])
        if not failing_tests:
            if "reason" in payload or "trace" in payload:
                failing_tests = [payload]
                
        for test in failing_tests:
            module = test.get("module", module)
            trace = test.get("trace", test.get("error", test.get("details", "")))
            
            base_name = module.strip("/").replace("/", "_").replace("-", "_").replace(".", "_") or "home"
            base_name = "".join(c for c in base_name if c.isalnum() or c == "_")
            
            pom_file = PAGES_DIR / f"{base_name}Page.ts"
            spec_file = TESTS_DIR / f"{base_name}.spec.ts"
            
            if not pom_file.exists() or not spec_file.exists():
                log.error("healer_files_not_found", module=module)
                result.unresolved.append(module)
                continue
                
            broken_pom = pom_file.read_text(encoding="utf-8")
            fixed = False
            
            for attempt in range(3):
                new_pom = await self._heal_pom_with_context(module, trace, broken_pom, attempt)
                if new_pom:
                    # Validate with AST gatekeeper
                    TEMP_DIR.mkdir(parents=True, exist_ok=True)
                    temp_pom = TEMP_DIR / f"{base_name}Page.ts"
                    temp_spec = TEMP_DIR / f"{base_name}.spec.ts"
                    
                    temp_pom.write_text(new_pom, encoding="utf-8")
                    temp_spec.write_text(spec_file.read_text(encoding="utf-8"), encoding="utf-8")
                    
                    proc = subprocess.run(
                        ["node", "validators/ast_validator.js", str(temp_pom), str(temp_spec)],
                        capture_output=True,
                        text=True
                    )
                    
                    if proc.returncode == 0:
                        # ── Phase 3: Meta LLM-as-a-Judge Quality Gate on Healed POM ──
                        try:
                            from agents.judge_agent import JudgeAgent
                            judge = JudgeAgent(threshold=4.0)
                            judge_eval = judge.evaluate(
                                module_name=module,
                                requirements_text=f"Healed POM for {module}",
                                pom_code=new_pom,
                                spec_code=temp_spec.read_text(encoding="utf-8") if temp_spec.exists() else "",
                                use_llm=False
                            )
                            log.info(
                                "healer_judge_evaluation_completed",
                                module=module,
                                score=judge_eval.overall_score,
                                passed=judge_eval.passed
                            )
                            if not judge_eval.passed:
                                log.warning("healer_judge_rejected", score=judge_eval.overall_score, critique=judge_eval.critique)
                                continue
                        except Exception as _judge_err:
                            log.warning("healer_judge_skipped", error=str(_judge_err))
                        # ─────────────────────────────────────────────────────────────

                        pom_file.write_text(new_pom, encoding="utf-8")
                        fixed = True
                        
                        # Also save back to context
                        from engine.pipeline_context import PipelineContext
                        ctx = PipelineContext.load(module)
                        if ctx:
                            ctx.set_generated_spec(pom_code=new_pom, spec_code=ctx.generation.spec_code, attempt=ctx.generation.generation_attempt)
                            ctx.save()
                            
                        break
                    else:
                        err_msg = proc.stdout or proc.stderr
                        log.warning("healer_ast_rejected", attempt=attempt, err=err_msg[:500])
                        # Feed AST error back to prompt in next iteration
                        trace = f"AST COMPILER ERROR ON PREVIOUS ATTEMPT:\\n{err_msg[:1000]}\\n\\nORIGINAL ERROR:\\n{trace}"
                    
            if fixed:
                result.healed.append(module)
                log.info("healing_complete", module=module)
                if self.stream:
                    from engine.event import Observation, EventSource
                    await self.stream.add_event(Observation(observation_type="healing_complete", content=json.dumps({"healed": [module], "fixmed": [], "unresolved": []})), EventSource.AGENT)
            else:
                result.unresolved.append(module)
                log.warning("heal_no_progress", module=module)
                
        return result

    async def _heal_pom_with_context(
        self,
        module: str,
        error_trace: str,
        broken_pom: str,
        attempt: int,
    ) -> str | None:
        import json
        import asyncio
        from utils.llm_client import call_llm
        from engine.pipeline_context import PipelineContext
        
        ctx = PipelineContext.load(module)
        if ctx:
            full_context = ctx.build_healer_context()
        else:
            full_context = f"Error: {error_trace}"

        prompt = f'''You are the Enterprise POM Healer. The Playwright tests have failed.
We use a strict Page Object Model (POM) architecture. You MUST fix the POM class directly. 
DO NOT modify the .spec.ts test files. DO NOT change the signature, class names, or variables.
ONLY update the locator definitions in the constructor or inside methods.

ERROR TRACE / COMPILER ISSUES:
{error_trace[:2000]}

BROKEN POM CLASS:
{broken_pom}

PIPELINE CONTEXT (Live DOM & Requirements):
{full_context}

HEALING RULES - ALL ARE MANDATORY:
1. NEVER output test.fixme(), test.skip(), waitForTimeout(), or force: true inside the POM.
2. ONLY update the failing Playwright locator, container scope, or action step in the POM.
3. Look at the "LIVE DOM WHEN TEST FAILED" to find the real structural element. Do NOT guess.
4. NEVER delete or weaken any test assertions in the .spec.ts file.
5. The output must be the COMPLETE and FULL TypeScript POM file (import statements, class, everything).

Return ONLY valid JSON:
{{"thought": "what locator broke and why, and how you are fixing it", 
  "fixed_pom": "complete TypeScript POM code"}}'''

        response = await asyncio.get_running_loop().run_in_executor(
            None, call_llm, prompt
        )

        try:
            if "`json" in response:
                response = response.split("`json")[1].split("`")[0]
            data = json.loads(response)
            fixed = data.get("fixed_pom", "")

            if not fixed:
                return None

            return fixed
        except Exception as e:
            log.error("healer_parse_failed", error=str(e))
            return None

    @staticmethod
    def _parse_llm_json(response: object) -> dict:
        """Parse LLM JSON safely, sanitizing invalid backslash escapes (e.g. \\/, \\d, \\s in regexes) on retry."""
        raw = str(response or "").strip()
        if "```" in raw:
            parts = raw.split("```")
            if len(parts) >= 2:
                raw = parts[1]
                if raw.startswith("json"):
                    raw = raw[4:]
                raw = raw.strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            sanitized = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", raw)
            data = json.loads(sanitized)
        return data if isinstance(data, dict) else {}

    async def propose_pom_patch(
        self,
        *,
        module: str,
        error_trace: str,
        aria_snapshot: str,
        broken_pom: str,
        spec_code: str,
        attempt: int = 0,
        previous_rejection: str = "",
        failure_dom_snapshot: dict | None = None,
    ) -> dict[str, str] | None:
        """Propose a bounded, failure-DOM-grounded POM locator repair (never mutates expect(...) lines)."""
        from utils.llm_client import call_llm

        non_loc, non_loc_reason = is_non_locator_matcher_error(error_trace)
        if non_loc:
            log.info("active_healer_bailout_non_locator_matcher", module=module, reason=non_loc_reason)
            return None

        rej_block = f"\nPREVIOUS PATCH REJECTED BY GUARD:\n{previous_rejection[:800]}\n" if previous_rejection else ""
        dom_block = (
            f"\nLIVE FAILURE DOM SNAPSHOT (failure_dom_snapshot.json — ONLY cite elements/attributes present here):\n"
            f"{json.dumps(failure_dom_snapshot, ensure_ascii=False)[:6000]}\n"
            if failure_dom_snapshot
            else ""
        )
        prompt = f"""You are a deterministic Playwright Repair Agent (Attempt {attempt + 1}/2).
A generated Playwright test failed during replay. Repair ONLY the failing locator or container scope in the POM class.

STRICT ANTI-CHEAT RULES (VIOLATION CAUSES IMMEDIATE REJECTION):
1. NEVER add `force: true`, `waitForTimeout`, `setTimeout`, `test.skip`, or `test.fixme`.
2. NEVER delete, comment out, weaken, or rewrite ANY `expect(...)` assertion in `.spec.ts` (keep `fixed_spec` null for locator repairs).
3. ONLY use real elements, roles, `id`, `nameAttr`, or `dataTestId` attributes present in the LIVE FAILURE DOM SNAPSHOT / ARIA SNAPSHOT below. NEVER guess `getByLabel(...)` if no accessible label exists in the failure DOM. NEVER emit raw CSS `:not(...)` exclusions or tag-prefixed CSS selectors like `textarea[name="..."]` or `input[id="..."]` — ONLY use Playwright semantic locators (`getByRole`, `getByLabel`, `getByText`, `getByTestId`) or AST-whitelisted bare `[name="..."]` / `#id`.
4. Preserve all public POM method/property names used by the spec, and preserve all `// [CHECKPOINT: ...]` and `// [PROVENANCE: ...]` comments.
5. Return the COMPLETE TypeScript POM file in `fixed_pom`. Set `fixed_spec` to null unless strictly required without altering any `expect(...)` line.

PLAYWRIGHT FAILURE ERROR & STACK:
{error_trace[:2500]}
{rej_block}{dom_block}
LIVE ARIA SNAPSHOT AT FAILURE (redacted):
{aria_snapshot[:6000]}

CURRENT SPEC FILE:
{spec_code[:4000]}

CURRENT FAILING POM FILE:
{broken_pom[:8000]}

Return ONLY valid JSON:
{{"thought": "exact root cause and minimal fix", "fixed_pom": "complete TypeScript POM code", "fixed_spec": null}}"""

        response = await asyncio.get_running_loop().run_in_executor(None, call_llm, prompt)
        try:
            data = self._parse_llm_json(response)
            fixed_pom = str(data.get("fixed_pom") or "").strip()
            raw_spec = data.get("fixed_spec")
            fixed_spec = str(raw_spec).strip() if isinstance(raw_spec, str) and raw_spec.strip() else ""
            if not fixed_pom and not fixed_spec:
                return None
            ok_rep, rep_reason = validate_healer_locator_repair(
                before_spec=spec_code,
                after_spec=fixed_spec or None,
                before_pom=broken_pom,
                after_pom=fixed_pom or broken_pom,
                failure_dom=failure_dom_snapshot,
            )
            if not ok_rep:
                log.warning("active_healer_locator_repair_rejected_grounding", module=module, reason=rep_reason)
                return None
            out: dict[str, str] = {"thought": str(data.get("thought") or ""), "fixed_pom": fixed_pom or broken_pom}
            if fixed_spec:
                out["fixed_spec"] = fixed_spec
            return out
        except Exception as exc:
            log.error("active_healer_propose_parse_failed", module=module, error=str(exc))
            return None

    async def propose_ablation_tightening(
        self,
        *,
        module: str,
        survived_mutations: list[dict],
        aria_snapshot: str,
        pom_code: str,
        spec_code: str,
        recorded_control_states: list[dict] | None = None,
        recorded_dom_text: str = "",
    ) -> dict[str, str] | None:
        """1-shot ablation-guided assertion tightening when SURVIVED > 0 with INFRA_ERROR == 0."""
        from utils.llm_client import call_llm

        surv_lines = []
        for sm in (survived_mutations or [])[:6]:
            surv_lines.append(
                f"- mutation_id={sm.get('mutation_id')} step={sm.get('step_index')} "
                f"kind={sm.get('action_kind')} target={sm.get('target_property')} "
                f"line={sm.get('line_number')} code={sm.get('ablated_line') or sm.get('source_line') or ''}"
            )
        surv_block = "\n".join(surv_lines) or "- (unlisted surviving action mutation)"
        ctrl_block = (
            json.dumps(recorded_control_states[:30], ensure_ascii=False)[:3000]
            if isinstance(recorded_control_states, list) and recorded_control_states
            else "(none recorded — do NOT invent any toHaveValue(...) assertions)"
        )
        dom_block = (recorded_dom_text or "")[:3000] or "(none recorded)"
        prompt = f"""You are a Playwright Assertion Tightening Agent (1-shot ablation hardening).
The Playwright test PASSED, but Action Ablation proved that removing the action(s) below STILL allowed the test to pass (`SURVIVED > 0`).

SURVIVING ACTION MUTATIONS (removing these did NOT fail any assertion):
{surv_block}

STRICT RULES (VIOLATION CAUSES IMMEDIATE REJECTION):
1. ADD one or more deterministic Playwright `await expect(...)` assertions in `.spec.ts` that verify the observable UI state change caused by the surviving action(s), grounded ONLY in the RECORDED POST-ACTION CONTROL STATES, RECORDED DOM TEXT, and OBSERVED ARIA SNAPSHOT below.
2. NEVER invent expected values (never guess `toHaveValue("")` or fabricated strings not present in RECORDED POST-ACTION CONTROL STATES or RECORDED DOM TEXT). If no observable post-action state change exists in the recorded data, return `{{"thought": "no grounded observable change", "fixed_spec": "", "fixed_pom": null}}`.
3. NEVER delete, weaken, or modify any existing `expect(...)` assertion or workflow action call.
4. NEVER add `force: true`, `waitForTimeout`, `setTimeout`, `test.skip`, `test.fixme`, or hollow assertions like `expect(true).toBe(true)`.
5. You may add a new read-only Locator property to the POM class if needed (`fixed_pom`), or leave `fixed_pom` null if only `.spec.ts` changes.
6. Keep all `// [CHECKPOINT: ...]` and `// [PROVENANCE: ...]` comments intact.
7. STRICT LOCATOR POLICY (AST Rule 3): NEVER use raw CSS or XPath selectors (no `locator('.class')`, `locator('div > span')`, or `:has-text()`). ONLY use Playwright semantic locators (`getByRole`, `getByLabel`, `getByPlaceholder`, `getByText`, `getByTestId`, or `[data-test="..."]`, `[name="..."]`, `#id`) or existing Page Object properties.

RECORDED POST-ACTION CONTROL STATES:
{ctrl_block}

RECORDED DOM TEXT:
{dom_block}

OBSERVED ARIA SNAPSHOT:
{aria_snapshot[:6000]}

CURRENT POM FILE:
{pom_code[:6000]}

CURRENT SPEC FILE:
{spec_code[:6000]}

Return ONLY valid JSON:
{{"thought": "what observable UI state proves the surviving action ran", "fixed_spec": "complete TypeScript spec code", "fixed_pom": null}}"""

        response = await asyncio.get_running_loop().run_in_executor(None, call_llm, prompt)
        try:
            data = self._parse_llm_json(response)
            fixed_spec = str(data.get("fixed_spec") or "").strip()
            raw_pom = data.get("fixed_pom")
            fixed_pom = str(raw_pom).strip() if isinstance(raw_pom, str) and raw_pom.strip() else ""
            if not fixed_spec:
                return None
            ok_ground, ground_reason = validate_tightened_spec_grounding(
                before_spec=spec_code,
                after_spec=fixed_spec,
                recorded_control_states=recorded_control_states,
                recorded_dom_text=recorded_dom_text,
                aria_snapshot=aria_snapshot,
            )
            if not ok_ground:
                log.warning("active_healer_tighten_rejected_ungrounded", module=module, reason=ground_reason)
                return None
            out: dict[str, str] = {"thought": str(data.get("thought") or ""), "fixed_spec": fixed_spec}
            if fixed_pom:
                out["fixed_pom"] = fixed_pom
            return out
        except Exception as exc:
            log.error("active_healer_tighten_parse_failed", module=module, error=str(exc))
            return None
