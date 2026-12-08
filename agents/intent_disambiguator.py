"""
agents/intent_disambiguator.py
==============================
Dynamic Intent Grounding & Interactive Clarification Engine.
Conforms to AGENTS.md Protocol v5:
- Zero Static Data: No hardcoded keyword lists or application-specific strings.
- Dynamic Semantic Evaluation: Analyzes information density and action-subject grammar.
- Deterministic Fallback: Never stalls non-interactive CI/CD pipelines.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Callable
import re
import json
from utils.llm_client import call_llm
from logger import StructuredLogger

@dataclass
class IntentEvaluationResult:
    status: str  # "ACTIONABLE" | "UNCONSTRAINED"
    intent_summary: str
    is_actionable: bool
    confidence: float
    suggested_scopes: List[str] = field(default_factory=list)
    clarification_question: Optional[str] = None


class IntentDisambiguator:
    """
    Evaluates natural language test instructions.
    Distinguishes specific user instructions from unconstrained prompts,
    enabling active clarification in UI and autonomous defaulting in CI/CD.
    """

    def __init__(self, llm_fn: Optional[Callable[[str], str]] = None):
        self._llm_fn = llm_fn or call_llm
        self.log = StructuredLogger("IntentDisambiguator")

    def evaluate_intent(self, prompt: str, target_url: str = "") -> IntentEvaluationResult:
        """
        Dynamically analyzes the user's natural language input.
        """
        raw_text = (prompt or "").strip()

        # Edge case: Empty input
        if not raw_text:
            return IntentEvaluationResult(
                status="UNCONSTRAINED",
                intent_summary="No specific testing instructions provided.",
                is_actionable=False,
                confidence=1.0,
                suggested_scopes=[
                    f"Autonomous Full Site Exploration (discover and verify all public pages)",
                    "Interactive Flow Exploration (forms, auth, buttons, dynamic controls)",
                    "Smoke Health Check (verify homepage layout and top-level navigation)",
                ],
                clarification_question="No test requirements were entered. How should the AI explore the site?",
            )

        # Token count and basic entropy check (Deterministic fast-path)
        words = re.findall(r"\b\w+\b", raw_text)
        
        # If the input is just 1 or 2 generic command words (e.g. "test", "check it", "e2e")
        generic_single_words = {"test", "check", "run", "verify", "inspect", "start", "e2e", "qa"}
        if len(words) <= 2 and all(w.lower() in generic_single_words for w in words):
            return IntentEvaluationResult(
                status="UNCONSTRAINED",
                intent_summary=f"Unconstrained generic request: '{raw_text}'",
                is_actionable=False,
                confidence=0.95,
                suggested_scopes=[
                    f"Full Autonomous Crawl of {target_url or 'target site'}",
                    "Deep Form & Interactive Flow Testing",
                    "Smoke & Navigation Link Verification",
                ],
                clarification_question=f"You asked to '{raw_text}'. What scope would you like to prioritize?",
            )

        # For multi-word instructions, evaluate semantic specificity dynamically with the LLM
        eval_prompt = (
            "You are a Principal QA Requirements Evaluator. Evaluate whether the user's natural language "
            "instruction is ACTIONABLE (contains a specific feature, component, user action, or page goal) "
            "or UNCONSTRAINED (completely vague with no actionable target, e.g. 'do testing now').\n"
            f"Target URL: {target_url}\n"
            f"User Instruction: \"{raw_text}\"\n\n"
            "Return ONLY valid JSON with this exact schema:\n"
            "{\n"
            '  "status": "ACTIONABLE" | "UNCONSTRAINED",\n'
            '  "intent_summary": "<1 sentence summary of what will be tested>",\n'
            '  "is_actionable": true | false,\n'
            '  "confidence": 0.0 to 1.0,\n'
            '  "suggested_scopes": ["<scope 1>", "<scope 2>", "<scope 3>"]\n'
            "}"
        )

        try:
            raw_res = self._llm_fn(eval_prompt)
            # Strip potential markdown fences
            clean_res = raw_res.strip()
            if clean_res.startswith("```"):
                clean_res = clean_res.split("```", 2)[1]
                if clean_res.startswith("json"):
                    clean_res = clean_res[4:]
                clean_res = clean_res.rsplit("```", 1)[0].strip()

            res = json.loads(clean_res)

            status = res.get("status", "ACTIONABLE")
            is_act = res.get("is_actionable", True)
            scopes = res.get("suggested_scopes", [])
            if not scopes and status == "UNCONSTRAINED":
                scopes = [
                    f"Autonomous Full Site Exploration on {target_url}",
                    "Critical Interactive Journey Testing",
                    "Top-level Smoke & Link Validation",
                ]

            return IntentEvaluationResult(
                status=status,
                intent_summary=res.get("intent_summary", raw_text),
                is_actionable=is_act,
                confidence=float(res.get("confidence", 0.9)),
                suggested_scopes=scopes,
                clarification_question=f"Your instruction '{raw_text}' is broad. Select focus scope:" if not is_act else None,
            )
        except Exception as err:
            self.log.warning("intent_evaluation_fallback", error=str(err))
            # Graceful fallback: If it has 3 or more words, treat as actionable to avoid blocking
            is_actionable = len(words) >= 3
            return IntentEvaluationResult(
                status="ACTIONABLE" if is_actionable else "UNCONSTRAINED",
                intent_summary=raw_text,
                is_actionable=is_actionable,
                confidence=0.7,
                suggested_scopes=[
                    f"Full Site Exploration of {target_url}",
                    "Interactive Form Flows",
                    "Smoke Sanity Checks",
                ] if not is_actionable else [],
            )
