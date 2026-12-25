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
    ) -> dict[str, str] | None:
        """Propose a bounded, anti-cheat paired POM + optional Spec repair given Playwright failure evidence."""
        from utils.llm_client import call_llm

        rej_block = f"\nPREVIOUS PATCH REJECTED BY GUARD:\n{previous_rejection[:800]}\n" if previous_rejection else ""
        prompt = f"""You are a deterministic Playwright Repair Agent (Attempt {attempt + 1}/2).
A generated Playwright test failed during replay. Repair the failing locator, container scope, action step in the POM class, and/or brittle assertion in the spec file if needed.

STRICT ANTI-CHEAT RULES (VIOLATION CAUSES IMMEDIATE REJECTION):
1. NEVER add `force: true`, `waitForTimeout`, `setTimeout`, `test.skip`, or `test.fixme`.
2. NEVER delete, comment out, or weaken any `WORKFLOW_OUTCOME` / `EXPLICIT_INTENT` assertion or reduce total assertion count.
3. ONLY fix the broken locator/container/action step or brittle text/regex matcher grounded in the LIVE ARIA SNAPSHOT AT FAILURE below.
4. Preserve all public POM method/property names used by the spec, and preserve all `// [CHECKPOINT: ...]` and `// [PROVENANCE: ...]` comments.
5. Return the COMPLETE TypeScript POM file in `fixed_pom`. Include `fixed_spec` (complete TypeScript spec) ONLY if the spec file itself also requires a repair; otherwise omit `fixed_spec` or set it to null.

PLAYWRIGHT FAILURE ERROR & STACK:
{error_trace[:2500]}
{rej_block}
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
        prompt = f"""You are a Playwright Assertion Tightening Agent (1-shot ablation hardening).
The Playwright test PASSED, but Action Ablation proved that removing the action(s) below STILL allowed the test to pass (`SURVIVED > 0`).

SURVIVING ACTION MUTATIONS (removing these did NOT fail any assertion):
{surv_block}

STRICT RULES (VIOLATION CAUSES IMMEDIATE REJECTION):
1. ADD one or more deterministic Playwright `await expect(...)` assertions in `.spec.ts` that verify the observable UI state change caused by the surviving action(s), grounded in the ARIA SNAPSHOT below.
2. NEVER delete, weaken, or modify any existing `expect(...)` assertion or workflow action call.
3. NEVER add `force: true`, `waitForTimeout`, `setTimeout`, `test.skip`, `test.fixme`, or hollow assertions like `expect(true).toBe(true)`.
4. You may add a new read-only Locator property to the POM class if needed (`fixed_pom`), or leave `fixed_pom` null if only `.spec.ts` changes.
5. Keep all `// [CHECKPOINT: ...]` and `// [PROVENANCE: ...]` comments intact.
6. STRICT LOCATOR POLICY (AST Rule 3): NEVER use raw CSS or XPath selectors (no `locator('.class')`, `locator('#id')`, `locator('div > span')`, or `:has-text()`). ONLY use Playwright semantic locators (`getByRole`, `getByLabel`, `getByPlaceholder`, `getByText`, `getByTestId`, or `[data-test="..."]`) or existing Page Object properties.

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
            out: dict[str, str] = {"thought": str(data.get("thought") or ""), "fixed_spec": fixed_spec}
            if fixed_pom:
                out["fixed_pom"] = fixed_pom
            return out
        except Exception as exc:
            log.error("active_healer_tighten_parse_failed", module=module, error=str(exc))
            return None
