"""Thread-safe execution/cost budget tracker and mutation score threshold evaluator."""
from __future__ import annotations

import threading
import time
from typing import Any


class RunBudgetTracker:
    """Tracks wall time, LLM tokens, and mutations executed with optional guardrails."""

    def __init__(
        self,
        *,
        max_wall_seconds: float | None = None,
        max_llm_tokens: int | None = None,
        max_mutations: int | None = None,
        clock_fn=None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock_fn or time.monotonic
        self._start_t = float(self._clock())
        self.max_wall_seconds = float(max_wall_seconds) if max_wall_seconds is not None else None
        self.max_llm_tokens = int(max_llm_tokens) if max_llm_tokens is not None else None
        self.max_mutations = int(max_mutations) if max_mutations is not None else None
        self.llm_tokens_used: int = 0
        self.mutations_executed: int = 0

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, float(self._clock()) - self._start_t)

    def record_tokens(self, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            self.llm_tokens_used += int(count)

    def record_mutation(self, count: int = 1) -> None:
        if count <= 0:
            return
        with self._lock:
            self.mutations_executed += int(count)

    def check_exceeded(self) -> str | None:
        """Return hard budget-exceeded reason (wall-time or LLM tokens), or None."""
        with self._lock:
            if self.max_wall_seconds is not None and self.elapsed_seconds >= self.max_wall_seconds:
                return "wall_time_exceeded"
            if self.max_llm_tokens is not None and self.llm_tokens_used >= self.max_llm_tokens:
                return "token_budget_exceeded"
            return None

    def check_cap_reached(self) -> bool:
        """Return True when the sample cap (max_mutations) has been reached (NOT a hard budget error)."""
        with self._lock:
            return self.max_mutations is not None and self.mutations_executed >= self.max_mutations

    def should_stop_mutations(self) -> bool:
        """Return True when no more mutations should be scheduled (either cap reached or budget exceeded)."""
        return self.check_exceeded() is not None or self.check_cap_reached()

    def to_status(self) -> dict[str, Any]:
        reason = self.check_exceeded()
        cap_reached = self.check_cap_reached()
        budget_exceeded = reason is not None
        with self._lock:
            return {
                "exceeded": budget_exceeded,
                "reason": reason,
                "cap_reached": cap_reached,
                "CAP_REACHED": cap_reached,
                "BUDGET_EXCEEDED": budget_exceeded,
                "elapsed_seconds": round(self.elapsed_seconds, 3),
                "llm_tokens_used": self.llm_tokens_used,
                "mutations_executed": self.mutations_executed,
            }


def evaluate_mutation_score_threshold(
    mutation_score: float | None,
    min_mutation_score: float | None,
) -> dict[str, Any]:
    """Evaluate whether computed mutation_score meets the configured minimum threshold."""
    if min_mutation_score is None:
        return {"enforced": False, "passed": True, "mutation_score": mutation_score, "min_mutation_score": None}
    if not (0.0 <= float(min_mutation_score) <= 1.0):
        raise ValueError("--min-mutation-score must be between 0.0 and 1.0")
    passed = mutation_score is not None and float(mutation_score) >= float(min_mutation_score)
    return {
        "enforced": True,
        "passed": passed,
        "mutation_score": mutation_score,
        "min_mutation_score": float(min_mutation_score),
    }
