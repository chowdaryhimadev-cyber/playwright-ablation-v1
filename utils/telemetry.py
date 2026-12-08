"""
utils/telemetry.py — Enterprise Token Cost & Latency Telemetry Engine
Protocol: AGENTS.md Protocol v5 (Deterministic, Enterprise-Grade, Zero Static Data)

Tracks exact prompt tokens, completion tokens, latency, and real-time USD costs
across all pipeline agents, providing executive ROI visibility and CI playback savings.
"""

from __future__ import annotations

import json
import time
import os
from pathlib import Path
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone

from logger import StructuredLogger

log = StructuredLogger("TelemetryEngine")

# Standard Model Pricing per 1,000,000 Tokens (USD)
# Configurable via environment variables if custom enterprise pricing is used
MODEL_PRICING: Dict[str, Dict[str, float]] = {
    "default_text": {
        "prompt": float(os.getenv("TOKEN_PRICE_TEXT_PROMPT", "0.50")),      # $0.50 / 1M tokens
        "completion": float(os.getenv("TOKEN_PRICE_TEXT_COMPLETION", "1.50")) # $1.50 / 1M tokens
    },
    "vision_baseline": {
        "prompt": float(os.getenv("TOKEN_PRICE_VISION_PROMPT", "10.00")),   # $10.00 / 1M tokens (Screenshot baseline)
        "completion": float(os.getenv("TOKEN_PRICE_VISION_COMPLETION", "30.00"))
    }
}

TELEMETRY_DEFAULT_PATH = Path("output/test-results/telemetry_audit.json")


class TelemetryCollector:
    """
    Singleton-capable telemetry engine that tracks token consumption,
    execution latency, and dollar savings across pipeline executions.
    """

    def __init__(self, output_path: Path | str = TELEMETRY_DEFAULT_PATH):
        self.output_path = Path(output_path)
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.events: List[Dict[str, Any]] = []
        self.start_time: float = time.time()

    def record_step(
        self,
        agent: str,
        operation: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        latency_ms: float = 0.0,
        metadata: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Records a discrete operational step with token count and latency.
        """
        total_tokens = prompt_tokens + completion_tokens

        # Calculate exact cost for this step
        pricing = MODEL_PRICING["default_text"]
        cost_usd = (
            (prompt_tokens / 1_000_000.0) * pricing["prompt"] +
            (completion_tokens / 1_000_000.0) * pricing["completion"]
        )

        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "agent": agent,
            "operation": operation,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "latency_ms": round(latency_ms, 2),
            "cost_usd": round(cost_usd, 6),
            "metadata": metadata or {}
        }

        self.events.append(event)
        self.save()
        return event

    def get_summary(self) -> Dict[str, Any]:
        """
        Calculates aggregate statistics, total cost, and dollar savings vs vision agents.
        """
        total_prompt = sum(e["prompt_tokens"] for e in self.events)
        total_completion = sum(e["completion_tokens"] for e in self.events)
        total_tokens = total_prompt + total_completion
        total_cost_usd = sum(e["cost_usd"] for e in self.events)
        total_latency_ms = sum(e["latency_ms"] for e in self.events)

        # Baseline calculation if screenshots were used (~2,500 vision tokens per step)
        step_count = max(1, len(self.events))
        vision_tokens_baseline = step_count * 2500
        vision_cost_usd = (vision_tokens_baseline / 1_000_000.0) * MODEL_PRICING["vision_baseline"]["prompt"]
        estimated_savings_usd = max(0.0, vision_cost_usd - total_cost_usd)

        return {
            "total_steps": len(self.events),
            "total_prompt_tokens": total_prompt,
            "total_completion_tokens": total_completion,
            "total_tokens": total_tokens,
            "total_cost_usd": round(total_cost_usd, 5),
            "total_latency_seconds": round(total_latency_ms / 1000.0, 2),
            "ci_playback_cost_usd": 0.00,  # Zero LLM costs in CI/CD
            "estimated_savings_usd": round(estimated_savings_usd, 4),
            "savings_percentage": round((estimated_savings_usd / max(0.0001, vision_cost_usd)) * 100.0, 1),
            "last_updated": datetime.now(timezone.utc).isoformat()
        }

    def save(self) -> None:
        """Persists telemetry audit data to JSON file atomically."""
        try:
            summary = self.get_summary()
            payload = {
                "summary": summary,
                "events": self.events[-100:]  # Store last 100 steps
            }
            tmp_file = self.output_path.with_suffix(".tmp")
            tmp_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp_file.replace(self.output_path)
        except Exception as e:
            log.warning("telemetry_save_failed", error=str(e)[:200])


# Global instance for easy import across pipeline agents
global_telemetry = TelemetryCollector()
