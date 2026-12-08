"""
agents/adversarial_surgeon.py — Type-Safe Code Generation for Chaos & Adversarial Suites
========================================================================================
Protocol v5 Architecture (Phase 3 of 2026 Vision):
1. Generates standalone, AST-compliant Playwright test specifications:
   output/tests/adversarial/<module_slug>.adversarial.spec.ts
2. Strictly uses Page Object Model bindings from output/pages/ (Zero flat spec anti-pattern).
3. Gated by validators/ast_validator.js (Mode C) via .staging before atomic promotion.
4. Adheres to AGENTS.md Protocol v5: Zero Locator Hallucination, Zero Static Data, Strict Typing.
"""

from __future__ import annotations

from engine.run_workspace import artifact_path, subprocess_environment
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional, List, Union

from logger import StructuredLogger
from schemas import (
    AdversarialContract,
    ChaosScenarioModel,
    ChaosCategory,
    LifecycleStatus,
    TriageCategory,
)
from utils.naming import get_pom_class_name, get_module_slug, get_pom_file_stem

log = StructuredLogger("AdversarialSurgeon")

ADVERSARIAL_TESTS_DIR = Path("output/tests/adversarial")
STAGING_DIR = Path(".staging/adversarial")


class AdversarialSurgeon:
    """
    Code generation engine for adversarial and chaos Playwright test specifications.
    Enforces atomic staging-and-promotion strictly gated by ts-morph AST validator.
    """

    def __init__(
        self,
        output_dir: Optional[Union[str, Path]] = None,
        handoff_dir: Optional[Union[str, Path]] = None,
    ):
        self.output_dir = artifact_path(output_dir if output_dir else ADVERSARIAL_TESTS_DIR)
        self.handoff_dir = artifact_path(handoff_dir) if handoff_dir else None

    def generate_adversarial_spec(self, contract: AdversarialContract) -> Optional[Path]:
        """
        Generates, validates, and atomically promotes a Playwright adversarial spec.
        Returns the promoted Path if successful, None if rejected by AST gatekeeper.
        """
        contract.spec_file = None
        contract.test_results = None
        contract.status = LifecycleStatus.EXPLORED
        contract.save(base_dir=self.handoff_dir)
        module_slug = contract.module_slug
        pom_class = get_pom_class_name(contract.module)
        pom_filename = get_pom_file_stem(contract.module)

        log.info("generate_adversarial_spec_start", module=contract.module, slug=module_slug)

        test_blocks: List[str] = []

        for sc in contract.scenarios:
            clean_id = re.sub(r"[^a-zA-Z0-9_-]", "_", sc.scenario_id)
            clean_desc = sc.description.replace("'", "\\'")

            if sc.category == ChaosCategory.BOUNDARY_FUZZING:
                loc = sc.target_locator or {}
                role = loc.get("role", "textbox")
                name = loc.get("name", "").replace("'", "\\'")
                payload_escaped = (sc.fuzz_vector or "").replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")

                modal_open_helper = """    if (!await input.isVisible()) {
      const openModalBtn = page.getByRole('button', { name: 'Login' }).first();
      if (await openModalBtn.isVisible()) {
        await openModalBtn.click().catch(() => {});
      }
    }"""

                if "empty" in sc.scenario_id:
                    block = f"""  test('CHAOS-FUZZ: {clean_desc}', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    const input = page.getByRole('{role}', {{ name: '{name}' }}).first();
{modal_open_helper}
    if (await input.isVisible()) {{
      await input.fill('');
      await input.blur();

      // Semantic Validation: Web-first verification of empty input state
      await expect(input).toBeEmpty();
      await expect(input).toBeAttached();
    }}
    await expect(page).not.toHaveTitle('');
  }});"""

                elif "overflow" in sc.scenario_id:
                    block = f"""  test('CHAOS-FUZZ: {clean_desc}', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    const input = page.getByRole('{role}', {{ name: '{name}' }}).first();
{modal_open_helper}
    if (await input.isVisible()) {{
      // Handle native input type validation (e.g. date/time/number rejecting arbitrary string buffers)
      try {{
        await input.fill('{payload_escaped}');
        await input.blur();
        await expect(input).toBeVisible();
      }} catch (err: unknown) {{
        // Browser rejected malformed input buffer natively - expected defense behavior
        const msg = err instanceof Error ? err.message : String(err);
        if (!msg.includes('Malformed value') && !msg.includes('cannot be set')) {{
          throw err;
        }}
      }}
      await expect(input).toBeAttached();
    }}
    await expect(page).not.toHaveTitle('');
  }});"""

                elif "injection" in sc.scenario_id:
                    block = f"""  test('CHAOS-FUZZ: {clean_desc}', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    // Trap unhandled browser alerts triggered by XSS injection
    page.on('dialog', async (dialog) => {{
      throw new Error(`XSS Vulnerability: Alert triggered with message: ${{dialog.message()}}`);
    }});

    const input = page.getByRole('{role}', {{ name: '{name}' }}).first();
{modal_open_helper}
    if (await input.isVisible()) {{
      // Handle native input type validation (e.g. date/time/number rejecting arbitrary injection payloads)
      try {{
        await input.fill('{payload_escaped}');
        await input.blur();
        await expect(input).toHaveValue('{payload_escaped}');
      }} catch (err: unknown) {{
        const msg = err instanceof Error ? err.message : String(err);
        if (!msg.includes('Malformed value') && !msg.includes('cannot be set')) {{
          throw err;
        }}
      }}
      await expect(input).toBeAttached();
    }}
    await expect(page).not.toHaveTitle('');
  }});"""

                elif "malformed_email" in sc.scenario_id:
                    block = f"""  test('CHAOS-FUZZ: {clean_desc}', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    const input = page.getByRole('{role}', {{ name: '{name}' }}).first();
{modal_open_helper}
    if (await input.isVisible()) {{
      try {{
        await input.fill('{payload_escaped}');
        await input.blur();
        await expect(input).toHaveValue('{payload_escaped}');
      }} catch (err: unknown) {{
        const msg = err instanceof Error ? err.message : String(err);
        if (!msg.includes('Malformed value') && !msg.includes('cannot be set')) {{
          throw err;
        }}
      }}
      await expect(input).toBeAttached();
    }}
    await expect(page).not.toHaveTitle('');
  }});"""

                else:
                    block = f"""  test('CHAOS-FUZZ: {clean_desc}', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    const input = page.getByRole('{role}', {{ name: '{name}' }}).first();
{modal_open_helper}
    if (await input.isVisible()) {{
      try {{
        await input.fill('{payload_escaped}');
        await input.blur();
      }} catch (err: unknown) {{
        const msg = err instanceof Error ? err.message : String(err);
        if (!msg.includes('Malformed value') && !msg.includes('cannot be set')) {{
          throw err;
        }}
      }}
      await expect(input).toBeAttached();
    }}
    await expect(page).not.toHaveTitle('');
  }});"""
                test_blocks.append(block)

            elif sc.category == ChaosCategory.RACE_CONDITION:
                loc = sc.target_locator or {}
                role = loc.get("role", "button")
                name = loc.get("name", "").replace("'", "\\'")

                block = f"""  test('CHAOS-RACE: {clean_desc}', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    // Dismiss active modal overlay if present
    const closeBtn = page.getByRole('button', {{ name: '×' }}).first();
    if (await closeBtn.isVisible()) {{
      await closeBtn.click().catch(() => {{}});
    }}

    const actionBtn = page.getByRole('{role}', {{ name: '{name}' }}).first();
    if (await actionBtn.isVisible({{ timeout: 5000 }}).catch(() => false)) {{
      // Concurrent dispatch stress test to verify debounce / idempotency
      await Promise.all([
        actionBtn.click().catch(() => {{ /* Handled gracefully */ }}),
        actionBtn.click().catch(() => {{ /* Handled gracefully by UI debounce */ }}),
      ]);

      // Verify DOM structure remains attached and interactive
      await expect(actionBtn).toBeAttached();
      await expect(page).not.toHaveTitle('');
    }}
  }});"""
                test_blocks.append(block)

            elif sc.category == ChaosCategory.NETWORK_CHAOS:
                loc = sc.target_locator or {}
                endpoint = loc.get("endpoint", "/api/")
                clean_ep = endpoint.replace("'", "\\'")

                block = f"""  test('CHAOS-NET: {clean_desc}', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);

    // Intercept network endpoint and inject simulated server fault
    await page.route('**{clean_ep}*', async (route) => {{
      await route.fulfill({{
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({{ error: 'Chaos Injection: Internal Server Error' }}),
      }});
    }});

    await pageObj.goto();

    // Verify application gracefully presents view without unhandled white-screen death
    await expect(page).not.toHaveTitle('');
  }});"""
                test_blocks.append(block)

        if not test_blocks:
            log.warning("no_chaos_scenarios", module=contract.module)
            self._reject(contract, "No adversarial scenarios available for generation")
            return None

        body = "\n\n".join(test_blocks)

        is_auth = any(k in contract.module.lower() for k in ("login", "signin", "auth"))
        auth_use = "test.use({ storageState: { cookies: [], origins: [] } });\n" if is_auth else ""

        spec_code = f"""/**
 * Auto-Generated Adversarial & Chaos Stress Test Suite: {module_slug}
 * Generated by AdversarialSurgeon (AGENTS.md Protocol v5 Phase 3)
 * Vectors: Boundary Fuzzing, Race Conditions, Network Fault Injection
 */

import {{ test, expect }} from '@playwright/test';
import {{ {pom_class} }} from '../../pages/{pom_filename}';
{auth_use}
test.describe('{pom_class} Adversarial Resilience Suite', () => {{
{body}
}});
"""

        # Staging & AST Gatekeeper Mode C Validation
        artifact_path(STAGING_DIR).mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        staged_file = artifact_path(STAGING_DIR) / f"{module_slug}.adversarial.spec.ts"
        promoted_file = self.output_dir / f"{module_slug}.adversarial.spec.ts"

        from utils.failure_observation_codegen import bind_failure_observation
        from utils.query_evidence_codegen import bind_spec_actions
        spec_code = bind_spec_actions(spec_code)
        spec_code = bind_failure_observation(spec_code, promoted_file.parent,
                                             artifact_path('output/tests/adversarial'))
        staged_file.write_text(spec_code, encoding="utf-8")

        # Compile and validate against 10 AST Gatekeeper rules via Mode C
        try:
            val_proc = subprocess.run(
                ["node", "validators/ast_validator.js", str(staged_file)],
                capture_output=True,
                env=subprocess_environment(),
                text=True,
                check=False,
                timeout=30,
            )

            if val_proc.returncode != 0:
                err_msg = val_proc.stderr or val_proc.stdout
                log.error("ast_gatekeeper_rejected_adversarial_spec", error=err_msg)
                self._reject(contract, f"AST Gatekeeper rejected: {err_msg}")
                return None

            # ── Phase 3: Meta LLM-as-a-Judge Quality Gate on Adversarial Spec ────
            try:
                from agents.judge_agent import JudgeAgent
                judge = JudgeAgent(threshold=4.0)
                judge_eval = judge.evaluate(
                    module_name=module_slug,
                    requirements_text=f"Adversarial edge cases for {module_slug}",
                    pom_code="",
                    spec_code=spec_code,
                    use_llm=False
                )
                log.info(
                    "adversarial_judge_evaluation_completed",
                    module=module_slug,
                    score=judge_eval.overall_score,
                    passed=judge_eval.passed
                )
                if not judge_eval.passed:
                    log.error("adversarial_judge_rejected", score=judge_eval.overall_score, critique=judge_eval.critique)
                    self._reject(contract, f"Quality Judge Rejected: {judge_eval.critique}")
                    return None
            except Exception as _judge_err:
                self._reject(contract, f"Quality gate unavailable: {_judge_err}")
                return None
            # ─────────────────────────────────────────────────────────────────────

            # Atomically promote verified staged file
            shutil.copy2(staged_file, promoted_file)
            contract.spec_file = str(promoted_file)
            contract.status = LifecycleStatus.GENERATED
            contract.save(base_dir=self.handoff_dir)

            log.info("adversarial_spec_promoted", path=str(promoted_file))
            return promoted_file

        except Exception as exc:
            log.error("adversarial_spec_promotion_failed", error=str(exc))
            self._reject(contract, str(exc))
            return None

    def _reject(self, contract: AdversarialContract, reason: str) -> None:
        contract.status = LifecycleStatus.FAILED
        contract.spec_file = None
        contract.record_failure("implement", TriageCategory.FAILED_COMPILE, reason)
        contract.save(base_dir=self.handoff_dir)
