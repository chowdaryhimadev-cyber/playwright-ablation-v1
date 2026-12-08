"""
agents/journey_surgeon.py
=========================
Generates multi-step, cross-module Playwright journey specifications
by composing generated Page Object Models into end-to-end user workflows.
Enforces AGENTS.md Protocol v5: Zero Static Data, Zero Locator Hallucination,
and full ts-morph AST compliance.
"""

from engine.run_workspace import artifact_path, subprocess_environment, owned_state_path
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Optional, List, Dict, Any, Union
from schemas import (
    JourneyGraphContract,
    JourneyActionType,
    LifecycleStatus,
    TriageCategory,
)
from utils.naming import (
    get_module_slug,
    get_pom_class_name,
    get_pom_file_stem,
)
from logger import StructuredLogger

log = StructuredLogger("JourneySurgeon")


class JourneySurgeon:
    """
    Generates TypeScript Playwright test specs for multi-step JourneyGraphContracts.
    """

    def __init__(
        self,
        output_tests_dir: str = "output/tests/journeys",
        pages_dir: str = "output/pages",
        handoff_dir: Optional[Union[str, Path]] = None,
    ):
        self.output_tests_dir = artifact_path(output_tests_dir)
        self.output_tests_dir.mkdir(parents=True, exist_ok=True)
        self.pages_dir = artifact_path(pages_dir)
        self.handoff_dir = artifact_path(handoff_dir) if handoff_dir else None

    def generate_journey_spec(self, journey: JourneyGraphContract) -> Path:
        """
        Synthesizes a type-safe, AST-compliant Playwright journey spec.
        """
        log.info("generating_journey_spec", journey_id=journey.journey_id)
        journey.spec_file = None
        journey.test_results = None
        journey.status = LifecycleStatus.EXPLORED
        journey.save(base_dir=self.handoff_dir)
        spec_file = owned_state_path(self.output_tests_dir / f"{journey.journey_id}.journey.spec.ts")

        # Determine POM classes and import statements for participating modules
        pom_imports: List[str] = []
        pom_instantiations: List[str] = []
        instantiated_vars: Dict[str, str] = {}

        for mod in journey.participating_modules:
            class_name = get_pom_class_name(mod)
            file_stem = get_pom_file_stem(mod)
            pom_file = self.pages_dir / f"{file_stem}.ts"

            if pom_file.exists():
                pom_imports.append(f"import {{ {class_name} }} from '../../pages/{file_stem}';")
                var_name = f"{class_name[0].lower()}{class_name[1:]}"
                pom_instantiations.append(f"    const {var_name} = new {class_name}(page);")
                instantiated_vars[mod] = var_name

        # Build test steps
        step_blocks: List[str] = []
        for tr in journey.transitions:
            action_lines = []
            mod_var = instantiated_vars.get(tr.module)

            if tr.action_type == JourneyActionType.NAVIGATE:
                if mod_var:
                    action_lines.append(f"      await {mod_var}.goto();")
                else:
                    slug = get_module_slug(tr.module)
                    route_suffix = "" if slug == "home" else tr.module
                    action_lines.append(f"      await page.goto(process.env.BASE_URL ? `${{process.env.BASE_URL}}{route_suffix}` : '{route_suffix or '/'}');")
            elif tr.action_type == JourneyActionType.CLICK and tr.locator:
                name = tr.locator.get("name", "").replace("'", "\\'")
                role = tr.locator.get("role", "button")
                # Zero locator hallucination: use semantic getByRole from AX snapshot with Playwright auto-waiting
                action_lines.append(f"      const btn = page.getByRole('{role}', {{ name: '{name}' }}).first();")
                action_lines.append("      await btn.waitFor({ state: 'visible', timeout: 10000 });")
                action_lines.append("      await btn.click();")
            elif tr.action_type == JourneyActionType.FILL and tr.locator:
                name = tr.locator.get("name", "").replace("'", "\\'")
                role = tr.locator.get("role", "textbox")
                action_lines.append(f"      const input = page.getByRole('{role}', {{ name: '{name}' }}).first();")
                action_lines.append("      await input.waitFor({ state: 'visible', timeout: 10000 });")
                name_l = name.lower()
                if "email" in name_l:
                    action_lines.append("      const fillValue = process.env.TEST_EMAIL || 'test-input';")
                elif "date" in name_l:
                    action_lines.append("      const fillValue = process.env.TEST_DATE_VALUE || '2026-10-15';")
                elif "time" in name_l:
                    action_lines.append("      const fillValue = process.env.TEST_TIME_VALUE || '12:00';")
                elif "pass" in name_l:
                    action_lines.append("      const fillValue = process.env.TEST_PASSWORD || 'Secret123!';")
                else:
                    action_lines.append("      const fillValue = process.env.TEST_INPUT_VALUE || 'test-query';")
                action_lines.append("      await input.fill(fillValue);")

            # Postcondition assertions
            for pc in tr.postconditions:
                origin = tr.postcondition_provenance.get(pc)
                if origin is not None:
                    action_lines.append(f"      // [PROVENANCE: {origin.value}]")
                action_lines.append(f"      await {pc};")

            inner_code = "\n".join(action_lines)
            clean_desc = tr.description.replace("'", "\\'")
            step_blocks.append(f"    await test.step('Step {tr.step_number}: {clean_desc}', async () => {{\n{inner_code}\n    }});")

        # One source-owned lifecycle implementation for creation and attested cleanup.
        fixture_blocks: List[str] = []
        fixture_imports: List[str] = []
        if journey.api_fixtures:
            from utils.fixture_lifecycle_codegen import lifecycle_hooks
            imports, hooks = lifecycle_hooks(journey.api_fixtures, self.output_tests_dir,
                                             self.pages_dir.parent / "fixtures")
            fixture_imports.append(imports)
            fixture_blocks.append(hooks)

        # Compose full TypeScript spec file
        all_imports = [
            "import { test, expect } from '@playwright/test';",
            *pom_imports,
            *fixture_imports,
        ]

        body_content = "\n\n".join(step_blocks)
        instantiation_block = "\n".join(pom_instantiations)
        fixtures_block_str = ("\n\n" + "\n\n".join(fixture_blocks)) if fixture_blocks else ""

        spec_code = f"""/**
 * Auto-Generated E2E Journey Spec: {journey.title}
 * Generated by JourneySurgeon (AGENTS.md Protocol v5)
 */
{chr(10).join(all_imports)}

test.describe('{journey.title}', () => {{{fixtures_block_str}
  test('{journey.description or journey.title}', async ({{ page }}) => {{
{instantiation_block}

{body_content}
  }});
}});
"""

        # Staging & AST Gatekeeper Validation
        staging_dir = artifact_path(".staging")
        staging_dir.mkdir(parents=True, exist_ok=True)
        staged_file = owned_state_path(staging_dir / f"{journey.journey_id}.journey.spec.ts")
        from utils.failure_observation_codegen import bind_failure_observation
        from utils.query_evidence_codegen import bind_spec_actions
        spec_code = bind_spec_actions(spec_code)
        spec_code = bind_failure_observation(spec_code, spec_file.parent,
                                             artifact_path('output/tests/journeys'))
        staged_file.write_text(spec_code, encoding="utf-8")

        # Execute ts-morph AST Gatekeeper (Mode C)
        try:
            res = subprocess.run(
                ["node", "validators/ast_validator.js", str(staged_file)],
                capture_output=True,
                text=True,
                timeout=30,
                env=subprocess_environment(),
            )
            if res.returncode != 0:
                out = (res.stdout + "\n" + res.stderr).strip()
                log.warning("journey_ast_validation_failed", journey_id=journey.journey_id, output=out)
                journey.status = LifecycleStatus.FAILED
                journey.record_failure("codegen", TriageCategory.AST_GATEKEEPER_FAIL, out)
                journey.save(base_dir=self.handoff_dir)
                raise RuntimeError(f"AST Gatekeeper rejected journey spec for {journey.journey_id}:\n{out}")
        except Exception as e:
            if journey.status == LifecycleStatus.FAILED:
                raise
            journey.status = LifecycleStatus.FAILED
            journey.record_failure("codegen", TriageCategory.AST_GATEKEEPER_FAIL, f"AST gate unavailable: {e}")
            journey.save(base_dir=self.handoff_dir)
            raise RuntimeError("Journey AST validation could not complete") from e

        # ── Phase 3: Meta LLM-as-a-Judge Quality Gate on Journey Spec ─────────
        try:
            from agents.judge_agent import JudgeAgent
            judge = JudgeAgent(threshold=4.0)
            judge_eval = judge.evaluate(
                module_name=journey.journey_id,
                requirements_text=getattr(journey, "description", "") or f"Journey test covering {journey.participating_modules}",
                pom_code="",
                spec_code=spec_code,
                use_llm=False
            )
            log.info(
                "journey_judge_evaluation_completed",
                journey_id=journey.journey_id,
                score=judge_eval.overall_score,
                passed=judge_eval.passed
            )
            if not judge_eval.passed:
                log.error("journey_judge_rejected", score=judge_eval.overall_score, critique=judge_eval.critique)
                journey.status = LifecycleStatus.FAILED
                journey.record_failure("codegen", TriageCategory.AST_GATEKEEPER_FAIL, f"Quality Judge Rejected: {judge_eval.critique}")
                journey.save(base_dir=self.handoff_dir)
                staged_file.unlink(missing_ok=True)
                raise RuntimeError(f"Quality Judge rejected journey spec ({judge_eval.overall_score}/5.0): {judge_eval.critique}")
        except RuntimeError as _judge_err:
            if journey.status != LifecycleStatus.FAILED:
                journey.status = LifecycleStatus.FAILED
                journey.record_failure("codegen", TriageCategory.AST_GATEKEEPER_FAIL, f"Quality gate unavailable: {_judge_err}")
                journey.save(base_dir=self.handoff_dir)
            raise
        except Exception as _judge_err:
            journey.status = LifecycleStatus.FAILED
            journey.record_failure("codegen", TriageCategory.AST_GATEKEEPER_FAIL, f"Quality gate unavailable: {_judge_err}")
            journey.save(base_dir=self.handoff_dir)
            raise RuntimeError("Journey quality validation could not complete") from _judge_err
        # ──────────────────────────────────────────────────────────────────────

        # Atomically promote validated spec to production output
        shutil.copyfile(staged_file, spec_file)
        staged_file.unlink(missing_ok=True)

        journey.spec_file = str(spec_file)
        journey.status = LifecycleStatus.GENERATED
        journey.save(base_dir=self.handoff_dir)

        log.info("journey_spec_generated", path=str(spec_file))
        return spec_file
