"""
agents/judge_agent.py
=====================
Implementation of Meta AI's LLM-as-a-Judge Quality Gate.
(Yuan et al., 2024 - "Self-Rewarding Language Models")

Evaluates synthesized Page Object Models and Playwright specs on a 1.0 - 5.0 rubric:
- Correctness: Does the test thoroughly verify the PRD requirements?
- Robustness: Does it handle dynamic web behavior, loading states, and avoid flakiness?
- Safety: Zero hardcoded credentials, zero raw CSS/XPath strings, strict POM scoping.

Threshold: score >= 4.0 required to promote to production test suite.
"""

from typing import List, Dict, Any, Optional, Tuple
from pydantic import BaseModel, Field
from utils.assertion_policy import inspect_assertions, inspect_requirement_coverage
import re
import json
import logging

logger = logging.getLogger("JudgeAgent")

PASSING_THRESHOLD = 4.0


class JudgeEvaluation(BaseModel):
    module: str
    overall_score: float = Field(ge=1.0, le=5.0)
    passed: bool
    correctness_score: float = Field(ge=1.0, le=5.0)
    robustness_score: float = Field(ge=1.0, le=5.0)
    safety_score: float = Field(ge=1.0, le=5.0)
    critique: str
    actionable_recommendations: List[str] = Field(default_factory=list)


class JudgeAgent:
    """
    Independent QA Code Quality Judge implementing the Meta LLM-as-a-Judge protocol.
    """

    def __init__(self, threshold: float = PASSING_THRESHOLD):
        self.threshold = threshold

    def evaluate_deterministic(
        self,
        module_name: str,
        requirements_text: str,
        pom_code: str,
        spec_code: str
    ) -> JudgeEvaluation:
        """
        Deterministic heuristic evaluator for rapid, reliable zero-token quality assessment.
        Checks static safety, structural POM hygiene, and assertion density.
        """
        recs = []
        safety_deductions = 0.0
        robustness_deductions = 0.0
        correctness_deductions = 0.0

        # Safety Check 1: Hardcoded credentials or emails
        email_pattern = r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+'
        if re.search(email_pattern, pom_code) or re.search(email_pattern, spec_code):
            safety_deductions += 3.0
            recs.append("CRITICAL SAFETY: Hardcoded email found. Use process.env.TEST_EMAIL.")

        # Safety Check 2: Raw locator() calls inside spec
        is_adversarial_or_journey_or_visual = any(
            k in text.lower()
            for text in (spec_code, requirements_text, module_name)
            for k in ("adversarial", "chaos", "journey", "visual")
        )
        if re.search(r'page\.locator\(', spec_code) or (not is_adversarial_or_journey_or_visual and re.search(r'page\.getByRole\(', spec_code)):
            safety_deductions += 1.5
            recs.append("POM VIOLATION: Spec file contains direct page locator calls instead of POM getters.")

        # Safety Check 3: Raw CSS/XPath strings
        if re.search(r'locator\([\'\"][.#][a-zA-Z0-9_-]+', pom_code):
            safety_deductions += 1.0
            recs.append("LOCATOR HALLUCINATION: CSS classes or IDs used in POM. Use semantic getByRole/getByLabel.")

        # Robustness Check 1: Arbitrary hardcoded sleep
        if "waitForTimeout" in spec_code or "waitForTimeout" in pom_code:
            robustness_deductions += 1.5
            recs.append("FLAKINESS: page.waitForTimeout used. Use web-first assertions or waitForLoadState.")

        # Robustness Check 2: Error handling / fixme presence for missing features
        if "test.fixme" in spec_code:
            # Having fixme for drifted features is considered GOOD compliance in our pipeline
            pass

        # Required structural assertion gate: density and regex matches cannot prove behavior.
        if spec_code:
            try:
                manifest = inspect_assertions(spec_code)
                if not manifest.get("quality_passed"):
                    correctness_deductions += 4.0
                    recs.append("CORRECTNESS FAILURE: Each test needs an awaited behavioral assertion with provenance; 0 expect() behavioral assertions, weak assertions, skipped tests or missing provenance cannot qualify.")
                    for test_record in manifest.get("tests", [])[:10]:
                        for assertion in test_record.get("assertions", [])[:10]:
                            if assertion.get("meaningful") and not assertion.get("awaited"):
                                recs.append(
                                    f"UNAWAITED BEHAVIORAL ASSERTION at {assertion.get('start')}: Add await to this expect() statement while preserving its actual state comparison and provenance."
                                )
                            if assertion.get("meaningful") and not assertion.get("provenance"):
                                recs.append(
                                    f"ASSERTION PROVENANCE at {assertion.get('start')}: Put exactly one supported provenance comment immediately before the await expect() statement. Compute expected values before that comment; no variable declaration may separate the comment from the assertion."
                                )
                try:
                    structured_requirements = json.loads(requirements_text)
                except (ValueError, TypeError):
                    structured_requirements = None
                if isinstance(structured_requirements, list):
                    coverage = inspect_requirement_coverage(structured_requirements, manifest)
                    if not coverage["passed"]:
                        correctness_deductions += 4.0
                        recs.append("DECLARED COVERAGE FAILURE: " + "; ".join(coverage["errors"]))
                        for requirement in structured_requirements[:10]:
                            if isinstance(requirement, dict):
                                recs.append(
                                    "REQUIRED OUTCOME " + str(requirement.get("req_id", requirement.get("id", "")))
                                    + ": " + str(requirement.get("expected_behavior", requirement.get("description", "")))
                                    + ". Assert this outcome with observed state, not merely control visibility or a URL. Do not invent missing state; report a gap when it cannot be observed."
                                )
            except Exception as exc:
                correctness_deductions += 4.0
                recs.append("CORRECTNESS FAILURE: Required assertion inspection unavailable: " + type(exc).__name__)

        # Correctness Check 2: Empty code check
        if (pom_code and len(pom_code.strip()) < 30) or (spec_code and "test(" in spec_code and len(spec_code.strip()) < 30):
            correctness_deductions += 4.0
            recs.append("EMPTY CODE: POM or Spec file is essentially empty.")

        safety_score = max(1.0, min(5.0, 5.0 - safety_deductions))
        robustness_score = max(1.0, min(5.0, 5.0 - robustness_deductions))
        correctness_score = max(1.0, min(5.0, 5.0 - correctness_deductions))

        overall = round((safety_score * 0.4) + (correctness_score * 0.35) + (robustness_score * 0.25), 2)
        # Strict Enterprise Gate: Overall >= threshold AND zero safety failures (safety_score >= 4.0)
        passed = (overall >= self.threshold) and (safety_score >= 4.0) and (correctness_score >= 3.5)

        critique = (
            f"Evaluated module '{module_name}'. "
            f"Safety: {safety_score}/5.0, Correctness: {correctness_score}/5.0, Robustness: {robustness_score}/5.0. "
            f"{'Code satisfies quality bar.' if passed else 'Quality gate rejected generated code.'}"
        )

        return JudgeEvaluation(
            module=module_name,
            overall_score=overall,
            passed=passed,
            correctness_score=correctness_score,
            robustness_score=robustness_score,
            safety_score=safety_score,
            critique=critique,
            actionable_recommendations=recs
        )

    def evaluate_llm(
        self,
        module_name: str,
        requirements_text: str,
        pom_code: str,
        spec_code: str
    ) -> Optional[JudgeEvaluation]:
        """
        Meta LLM-as-a-Judge evaluation prompt.
        Uses external LLM to review code quality and score strictly against rubric.
        """
        try:
            from utils.llm_client import call_llm, _strip_markdown
            prompt = f"""<system>
You are an Elite QA Architect acting as an LLM Judge under Meta's Self-Rewarding evaluation protocol.
Grade the provided Page Object Model and Playwright test spec on a strict 1.0 to 5.0 scale:

1. Correctness (1.0-5.0): Does it assert the exact requirements without hallucinating features? Note: Using test.fixme() to document requirements whose elements are not yet present in the initial DOM is expected enterprise practice and must NOT be penalized.
2. Robustness (1.0-5.0): Are assertions web-first? Are dynamic states/modals handled gracefully?
3. Safety (1.0-5.0): Are credentials dynamic (no hardcoded passwords/emails)? Are raw selectors avoided?

Threshold for PASS is overall score >= 4.0.
Output MUST be a valid JSON object matching this schema:
{{
  "overall_score": 4.5,
  "passed": true,
  "correctness_score": 4.5,
  "robustness_score": 4.5,
  "safety_score": 5.0,
  "critique": "Detailed explanation of grading decisions...",
  "actionable_recommendations": ["Recommendation 1", "Recommendation 2"]
}}
</system>

<module>{module_name}</module>
<requirements>
{requirements_text}
</requirements>

<pom_code>
{pom_code}
</pom_code>

<spec_code>
{spec_code}
</spec_code>

JSON Evaluation:"""
            res = call_llm(prompt)
            if isinstance(res, str):
                cleaned = _strip_markdown(res)
                data = json.loads(cleaned)
                overall = float(data.get("overall_score", 1.0))
                return JudgeEvaluation(
                    module=module_name,
                    overall_score=overall,
                    passed=overall >= self.threshold,
                    correctness_score=float(data.get("correctness_score", 1.0)),
                    robustness_score=float(data.get("robustness_score", 1.0)),
                    safety_score=float(data.get("safety_score", 1.0)),
                    critique=str(data.get("critique", "LLM evaluation completed.")),
                    actionable_recommendations=data.get("actionable_recommendations", [])
                )
        except Exception as exc:
            logger.debug(f"LLM Judge evaluation error, using deterministic judge: {exc}")
        return None

    def evaluate(
        self,
        module_name: str,
        requirements_text: str,
        pom_code: str,
        spec_code: str,
        use_llm: bool = False
    ) -> JudgeEvaluation:
        """
        Runs Judge evaluation. If use_llm is requested and succeeds, returns LLM judge;
        otherwise executes high-speed deterministic heuristic evaluation.
        """
        det_eval = self.evaluate_deterministic(module_name, requirements_text, pom_code, spec_code)
        if not det_eval.passed:
            return det_eval
        if use_llm:
            llm_eval = self.evaluate_llm(module_name, requirements_text, pom_code, spec_code)
            if llm_eval:
                logger.info(f"LLM Judge evaluated {module_name}: {llm_eval.overall_score}/5.0 (Passed={llm_eval.passed})")
                return llm_eval

        logger.info(f"Deterministic Judge evaluated {module_name}: {det_eval.overall_score}/5.0 (Passed={det_eval.passed})")
        return det_eval
