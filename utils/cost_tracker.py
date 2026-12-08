"""
utils/cost_tracker.py
=====================
Production LLM Cost Tracker.

Tracks token usage and estimated USD cost across every call_llm() invocation
during a pipeline run. Writes a cost_report.json to output/ at the end of
the run so the team knows exactly how much each pipeline execution costs.

Pricing as of June 2025 (per 1M tokens):
  - Anthropic claude-haiku-4-5:  input $0.80, output $4.00
  - OpenRouter gemini-2.5-flash: input $0.15, output $0.60
  - Groq llama-3.3-70b:          input $0.59, output $0.79
  - Gemini 2.5 Flash (direct):   input $0.15, output $0.60
"""

from __future__ import annotations

import json
import time
import threading
from pathlib import Path
from dataclasses import dataclass, field, asdict
from functools import lru_cache
from engine.run_workspace import current_workspace, owned_state_path

COST_REPORT_PATH = Path("output/cost_report.json")

# Pricing table: (input_per_1M, output_per_1M) in USD
_PRICING: dict[str, tuple[float, float]] = {
    "Anthropic":          (0.80,  4.00),
    "OpenRouter":         (0.15,  0.60),
    "Groq":               (0.59,  0.79),
    "Gemini":             (0.15,  0.60),
    "Multimodal-Anthropic": (3.00, 15.00),
    "Multimodal-OpenRouter": (0.15, 0.60),
}

try:
    import tiktoken
    _TOKENIZER = tiktoken.get_encoding("cl100k_base")
except Exception:
    _TOKENIZER = None

_CHARS_PER_TOKEN = 3.5


@dataclass
class CallRecord:
    provider:       str
    input_tokens:   int
    output_tokens:  int
    cost_usd:       float
    timestamp:      float = field(default_factory=time.time)


@dataclass
class CostSummary:
    total_calls:    int   = 0
    total_input_tokens:  int   = 0
    total_output_tokens: int   = 0
    total_cost_usd: float = 0.0
    by_provider:    dict  = field(default_factory=dict)
    records:        list  = field(default_factory=list)
    run_start:      float = field(default_factory=time.time)
    run_end:        float = 0.0


class CostTracker:
    """
    Thread-safe singleton cost tracker.
    Use CostTracker.get() to get the global instance.
    """
    _instance: "CostTracker | None" = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self._summary = CostSummary()
        self._rlock   = threading.Lock()
        self._report_path = owned_state_path(COST_REPORT_PATH)

    @classmethod
    @lru_cache(maxsize=128)
    def _for_owner(cls, root: Path, run_id: str) -> "CostTracker":
        return cls()

    @classmethod
    def get(cls) -> "CostTracker":
        with cls._lock:
            owner = current_workspace()
            if owner:
                return cls._for_owner(owner.root, owner.run_id)
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset(cls) -> None:
        """Call at the start of each pipeline run to clear previous data."""
        with cls._lock:
            owner = current_workspace()
            if owner:
                tracker = cls._for_owner(owner.root, owner.run_id)
                with tracker._rlock:
                    tracker._summary = CostSummary()
            else:
                cls._instance = cls()

    def record(self, provider: str, prompt: str, response: str) -> None:
        """
        Record one LLM call. Uses tiktoken for precise token counting when available.
        """
        if _TOKENIZER is not None:
            try:
                input_tokens  = max(1, len(_TOKENIZER.encode(prompt)))
                output_tokens = max(1, len(_TOKENIZER.encode(response)))
            except Exception:
                input_tokens  = max(1, int(len(prompt)   / _CHARS_PER_TOKEN))
                output_tokens = max(1, int(len(response) / _CHARS_PER_TOKEN))
        else:
            input_tokens  = max(1, int(len(prompt)   / _CHARS_PER_TOKEN))
            output_tokens = max(1, int(len(response) / _CHARS_PER_TOKEN))


        prices = _PRICING.get(provider, (1.00, 5.00))  # conservative fallback
        cost   = (
            (input_tokens  / 1_000_000) * prices[0]
            + (output_tokens / 1_000_000) * prices[1]
        )

        record = CallRecord(
            provider=provider,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=round(cost, 6),
        )

        with self._rlock:
            s = self._summary
            s.total_calls          += 1
            s.total_input_tokens   += input_tokens
            s.total_output_tokens  += output_tokens
            s.total_cost_usd       = round(s.total_cost_usd + cost, 6)
            s.records.append(asdict(record))

            bp = s.by_provider.setdefault(provider, {
                "calls": 0, "input_tokens": 0,
                "output_tokens": 0, "cost_usd": 0.0,
            })
            bp["calls"]         += 1
            bp["input_tokens"]  += input_tokens
            bp["output_tokens"] += output_tokens
            bp["cost_usd"]      = round(bp["cost_usd"] + cost, 6)

    def summary(self) -> dict:
        with self._rlock:
            s = self._summary
            s.run_end = time.time()
            return asdict(s)

    def save(self) -> None:
        """Write the cost report to output/cost_report.json."""
        target = owned_state_path(self._report_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = self.summary()
        target.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def print_summary(self) -> None:
        """Print a human-readable cost summary to stdout."""
        s = self.summary()
        duration = s["run_end"] - s["run_start"]
        print(f"\n{'💰 ' + '='*55}")
        print(f"   LLM COST REPORT")
        print(f"   {'='*55}")
        print(f"   Total Calls    : {s['total_calls']}")
        print(f"   Input Tokens   : {s['total_input_tokens']:,}")
        print(f"   Output Tokens  : {s['total_output_tokens']:,}")
        print(f"   Total Cost     : ${s['total_cost_usd']:.4f} USD")
        print(f"   Run Duration   : {duration:.0f}s")
        print(f"   By Provider:")
        for provider, data in s["by_provider"].items():
            print(f"     {provider:<20}: {data['calls']} calls | ${data['cost_usd']:.4f}")
        print(f"   Full report    : {COST_REPORT_PATH}")
        print(f"   {'='*55}\n")
