"""Per-Agent Flight Recorder (`agent_audit.jsonl`) and Failure Autopsy (`failure_autopsy.json`) for v4/v5 pipelines."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Literal

AuditStage = Literal[
    "INIT_LISTENER",
    "CONTRACT_PLANNER",
    "BROWSER_EXPLORER",
    "POSTCONDITION_BINDER",
    "EMITTER_AND_REPAIR",
    "ABLATION_GATE",
]
AuditStatus = Literal["start", "pass", "retry", "fail"]


class AgentAuditRecorder:
    """Append-only structured JSONL recorder tracking stage entry/exit/retry/failure across all 6 pipeline stages."""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = Path(run_dir)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.audit_path = self.run_dir / "agent_audit.jsonl"
        self.events: list[dict[str, Any]] = []

    def emit(
        self,
        stage: AuditStage,
        owner_code: str,
        status: AuditStatus,
        *,
        subgoal_id: str | None = None,
        turn: int | None = None,
        duration_ms: int | None = None,
        detail: str = "",
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "stage": stage,
            "owner_code": owner_code,
            "status": status,
            "subgoal_id": subgoal_id,
            "turn": turn,
            "duration_ms": duration_ms,
            "detail": str(detail or "")[:400],
        }
        self.events.append(rec)
        try:
            with self.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return rec


def _find_newest_trace_zip(out_dir: Path | None) -> str | None:
    if out_dir is None:
        return None
    tr_root = Path(out_dir) / "test-results"
    if not tr_root.is_dir():
        return None
    zips = [p for p in tr_root.rglob("trace.zip") if p.is_file()]
    if not zips:
        return None
    zips.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(zips[0].resolve())


def build_and_write_failure_autopsy(
    run_dir: Path,
    *,
    passed: bool,
    first_failed_agent: AuditStage | None = None,
    owner_code: str | None = None,
    failure_code: str | None = None,
    subgoal_id: str | None = None,
    turn_range: str | None = None,
    expected_pc: dict[str, Any] | None = None,
    observed_aria_excerpt: str | None = None,
    pageerror_details: dict[str, Any] | None = None,
    explorer_actions_completed: int = 0,
    vision_calls: int = 0,
    repair_rounds_used: int = 0,
    out_dir: Path | None = None,
    trace_zip_path: str | None = None,
) -> dict[str, Any]:
    """Write `failure_autopsy.json` pinning the exact first failing stage/code (or clean PASSED record)."""
    resolved_zip = trace_zip_path or _find_newest_trace_zip(out_dir)
    if passed:
        payload: dict[str, Any] = {
            "status": "PASSED",
            "first_failed_agent": None,
            "owner_code": None,
            "failure_code": None,
            "subgoal_id": None,
            "turn_range": None,
            "expected_pc": None,
            "observed_aria_excerpt": None,
            "pageerror_details": None,
            "explorer_actions_completed": int(explorer_actions_completed),
            "vision_calls": int(vision_calls),
            "repair_rounds_used": int(repair_rounds_used),
            "trace_zip_path": resolved_zip,
        }
    else:
        payload = {
            "status": "FAILED",
            "first_failed_agent": first_failed_agent,
            "owner_code": owner_code,
            "failure_code": failure_code,
            "subgoal_id": subgoal_id,
            "turn_range": turn_range,
            "expected_pc": expected_pc,
            "observed_aria_excerpt": (str(observed_aria_excerpt)[:1800] if observed_aria_excerpt else None),
            "pageerror_details": pageerror_details,
            "explorer_actions_completed": int(explorer_actions_completed),
            "vision_calls": int(vision_calls),
            "repair_rounds_used": int(repair_rounds_used),
            "trace_zip_path": resolved_zip,
        }
    out_path = Path(run_dir) / "failure_autopsy.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return payload
