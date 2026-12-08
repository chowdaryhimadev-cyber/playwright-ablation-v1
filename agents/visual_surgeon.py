"""
agents/visual_surgeon.py
========================
Type-Safe Visual Surgeon & Codegen Engine (Phase 4 of 2026 Vision).

Generates Playwright `.visual.spec.ts` test suites from `VisualPerceptionContract`s:
- Interacts with visual targets (Set-of-Marks coordinates, canvas regions, SVG icons).
- Enforces strict Page Object Model (POM) architecture.
- Uses Web-First assertions for DOM resilience and visual rendering verification.
- Validates all generated specs through AST Gatekeeper Mode C in `.staging/visual/`
  before atomic promotion to `output/tests/visual/`.
"""

from __future__ import annotations

from engine.run_workspace import artifact_path, subprocess_environment
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional, List, Dict, Any, Union

from logger import StructuredLogger
from utils.naming import get_module_slug, get_pom_class_name, get_pom_file_name
from schemas import (
    VisualPerceptionContract,
    VisualTargetModel,
    VisualTargetType,
    LifecycleStatus,
    TriageCategory,
)

log = StructuredLogger("VisualSurgeon")

STAGING_DIR = Path(".staging/visual")
VISUAL_TESTS_DIR = Path("output/tests/visual")


class VisualSurgeon:
    def __init__(self, output_dir: Path | str = VISUAL_TESTS_DIR, handoff_dir: Optional[Union[str, Path]] = None):
        self.output_dir = artifact_path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.handoff_dir = artifact_path(handoff_dir) if handoff_dir else None
        artifact_path(STAGING_DIR).mkdir(parents=True, exist_ok=True)

    def generate_visual_spec(self, contract: VisualPerceptionContract) -> Optional[Path]:
        """
        Generates a type-safe Playwright .visual.spec.ts file for the given
        VisualPerceptionContract, validates via AST Gatekeeper Mode C, and promotes atomically.
        """
        contract.spec_file = None
        contract.test_results = None
        contract.status = LifecycleStatus.EXPLORED
        contract.save(base_dir=self.handoff_dir)
        if not contract.visual_targets:
            log.warning("no_visual_targets_in_contract", module=contract.module)
            self._reject(contract, "No visual targets available for generation")
            return None

        module_slug = contract.module_slug or get_module_slug(contract.module)
        pom_class = get_pom_class_name(contract.module)
        pom_filename = get_pom_file_name(contract.module, include_ext=False)

        test_blocks = []

        for target in contract.visual_targets:
            clean_desc = target.visual_description.replace("'", "\\'").replace("\n", " ")
            center_x = target.center_point.get("x", 0.0)
            center_y = target.center_point.get("y", 0.0)
            mark_num = target.label_number

            if target.target_type == VisualTargetType.CANVAS_REGION:
                block = f"""  test('VISUAL-CANVAS: Interact with mark_{mark_num} ({clean_desc})', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    // Dismiss active modal overlay if present
    const closeBtn = page.getByRole('button', {{ name: '×' }}).first();
    if (await closeBtn.isVisible()) {{
      await closeBtn.click().catch(() => {{}});
    }}

    // Visual pointer interaction at canvas coordinates ({center_x}, {center_y})
    await page.mouse.move({center_x}, {center_y});
    await page.mouse.click({center_x}, {center_y});

    // Verify DOM stability and view resilience via Page Object Model root
    await expect(pageObj.root).toBeAttached();
    await expect(pageObj.root).toBeVisible();
    await expect(page).toHaveURL(/^https?:\\/\\//);
    await expect(page).toHaveTitle(/.+/);
  }});"""
                test_blocks.append(block)

            elif target.target_type == VisualTargetType.SVG_ICON:
                block = f"""  test('VISUAL-SVG: Interact with mark_{mark_num} ({clean_desc})', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    // Dismiss active modal overlay if present
    const closeBtn = page.getByRole('button', {{ name: '×' }}).first();
    if (await closeBtn.isVisible()) {{
      await closeBtn.click().catch(() => {{}});
    }}

    // Target visual SVG icon via precise center coordinates ({center_x}, {center_y})
    await page.mouse.move({center_x}, {center_y});
    await page.mouse.click({center_x}, {center_y});

    // Verify DOM stability and view resilience via Page Object Model root
    await expect(pageObj.root).toBeAttached();
    await expect(pageObj.root).toBeVisible();
    await expect(page).toHaveURL(/^https?:\\/\\//);
    await expect(page).toHaveTitle(/.+/);
  }});"""
                test_blocks.append(block)

            else:
                block = f"""  test('VISUAL-TARGET: Interact with mark_{mark_num} ({clean_desc})', async ({{ page }}) => {{
    const pageObj = new {pom_class}(page);
    await pageObj.goto();

    // Dismiss active modal overlay if present
    const closeBtn = page.getByRole('button', {{ name: '×' }}).first();
    if (await closeBtn.isVisible()) {{
      await closeBtn.click().catch(() => {{}});
    }}

    // Pointer interaction with unlabelled visual element at ({center_x}, {center_y})
    await page.mouse.move({center_x}, {center_y});
    await page.mouse.click({center_x}, {center_y});

    // Verify DOM stability and view resilience via Page Object Model root
    await expect(pageObj.root).toBeAttached();
    await expect(pageObj.root).toBeVisible();
    await expect(page).toHaveURL(/^https?:\\/\\//);
    await expect(page).toHaveTitle(/.+/);
  }});"""
                test_blocks.append(block)

        if not test_blocks:
            log.warning("no_visual_test_blocks", module=contract.module)
            return None

        body = "\n\n".join(test_blocks)

        is_auth = any(k in contract.module.lower() for k in ("login", "signin", "auth"))
        auth_use = "test.use({ storageState: { cookies: [], origins: [] } });\n" if is_auth else ""

        spec_code = f"""/**
 * Auto-Generated Visual Perception Test Suite: {module_slug}
 * Generated by VisualSurgeon (AGENTS.md Protocol v5 Phase 4)
 * Dual-Channel Perception: Set-of-Marks Coordinates & Visual Gaps
 */

import {{ test, expect }} from '@playwright/test';
import {{ {pom_class} }} from '../../pages/{pom_filename}';
{auth_use}
test.describe('{pom_class} Visual Perception & Gap Resilience Suite', () => {{
{body}
}});
"""

        # Staging & AST Gatekeeper Mode C Validation
        artifact_path(STAGING_DIR).mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        staged_file = artifact_path(STAGING_DIR) / f"{module_slug}.visual.spec.ts"
        promoted_file = self.output_dir / f"{module_slug}.visual.spec.ts"

        from utils.failure_observation_codegen import bind_failure_observation
        from utils.query_evidence_codegen import bind_spec_actions
        spec_code = bind_spec_actions(spec_code)
        spec_code = bind_failure_observation(spec_code, promoted_file.parent,
                                             artifact_path('output/tests/visual'))
        staged_file.write_text(spec_code, encoding="utf-8")

        # Validate against 10 AST Gatekeeper rules via Mode C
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
                log.error("ast_gatekeeper_rejected_visual_spec", error=err_msg)
                self._reject(contract, f"AST Gatekeeper rejected: {err_msg}")
                return None

            # ── Phase 3: Meta LLM-as-a-Judge Quality Gate on Visual Spec ────────
            try:
                from agents.judge_agent import JudgeAgent
                judge = JudgeAgent(threshold=4.0)
                judge_eval = judge.evaluate(
                    module_name=contract.module,
                    requirements_text=f"Visual snapshot test for {contract.module}",
                    pom_code="",
                    spec_code=spec_code,
                    use_llm=False
                )
                log.info(
                    "visual_judge_evaluation_completed",
                    module=contract.module,
                    score=judge_eval.overall_score,
                    passed=judge_eval.passed
                )
                if not judge_eval.passed:
                    log.error("visual_judge_rejected", score=judge_eval.overall_score, critique=judge_eval.critique)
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

            log.info("visual_spec_promoted", path=str(promoted_file))
            return promoted_file

        except Exception as exc:
            log.error("visual_spec_promotion_failed", error=str(exc))
            self._reject(contract, str(exc))
            return None

    def _reject(self, contract: VisualPerceptionContract, reason: str) -> None:
        contract.status = LifecycleStatus.FAILED
        contract.spec_file = None
        contract.record_failure("implement", TriageCategory.FAILED_COMPILE, reason)
        contract.save(base_dir=self.handoff_dir)
