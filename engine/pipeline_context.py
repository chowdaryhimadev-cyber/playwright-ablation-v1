from __future__ import annotations

from engine.run_workspace import artifact_path, current_workspace, owned_state_path
import json
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

CONTEXT_DIR = Path("output/pipeline_contexts")


@dataclass
class RequirementContext:
    req_id:       str
    description:  str
    user_actions: str = ""
    preconditions: str = ""
    priority:     str = "P1"
    confidence:   float = 0.0
    feature_name: str = ""
    expected_behavior: str = ""
    validation_error_handling: str = ""
    confidence_reason: str = ""
    requires_visual_check: bool = False
    requires_api_check: bool = False


@dataclass
class DOMContext:
    module:           str
    stable_locators:  list[dict] = field(default_factory=list)
    moderate_locators: list[dict] = field(default_factory=list)
    raw_snapshot:     str = ""
    accessibility_gap: bool = False
    gap_report:       dict = field(default_factory=dict)
    pages_mapped:     list[str] = field(default_factory=list)


@dataclass
class GenerationContext:
    pom_code:         str = ""
    spec_code:        str = ""
    action_schema:    dict = field(default_factory=dict)
    generation_attempt: int = 0
    sanitized:        bool = False


@dataclass
class ReviewContext:
    passed:           bool = False
    violations:       list[dict] = field(default_factory=list)
    warnings:         list[dict] = field(default_factory=list)
    review_attempt:   int = 0


@dataclass
class ExecutionContext:
    passed:           bool = False
    error_trace:      str = ""
    playwright_output: str = ""
    screenshot_b64:   str = ""
    failure_category: str = ""
    attempt:          int = 0
    dom_at_failure:   str = ""


@dataclass
class HealingContext:
    attempts:         list[dict] = field(default_factory=list)
    current_attempt:  int = 0
    last_fixed_spec:  str = ""
    converged:        bool = False


@dataclass
class PipelineContext:
    run_id:      str = ""
    module:      str = ""
    base_url:    str = ""
    prd_path:    str = ""
    created_at:  str = ""
    
    requirements: list[RequirementContext] = field(default_factory=list)
    dom:          DOMContext = field(default_factory=lambda: DOMContext(module=""))
    generation:   GenerationContext = field(default_factory=GenerationContext)
    review:       ReviewContext = field(default_factory=ReviewContext)
    execution:    ExecutionContext = field(default_factory=ExecutionContext)
    healing:      HealingContext = field(default_factory=HealingContext)
    
    final_status: str = "pending"
    rtm_evidence: dict = field(default_factory=dict)

    @classmethod
    def create(cls, module: str, base_url: str = "", prd_path: str = "") -> "PipelineContext":
        owner = current_workspace()
        return cls(
            run_id     = owner.run_id if owner else str(uuid.uuid4())[:8],
            module     = module,
            base_url   = base_url or (owner.target_url if owner else ""),
            prd_path   = prd_path,
            created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            dom        = DOMContext(module=module),
        )

    @classmethod
    def load(cls, module: str) -> "PipelineContext | None":
        path = cls._context_path(module)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("module") != module:
                return None
            owner = current_workspace()
            if owner and (data.get("run_id") != owner.run_id or data.get("base_url") != owner.target_url):
                return None
            return cls._from_dict(data)
        except Exception:
            return None

    def add_requirements(self, requirements: list[dict]) -> None:
        if not isinstance(requirements, list) or any(
            not isinstance(record, dict)
            or any(not isinstance(record.get(key), str) or not record[key].strip()
                   for key in ("req_id", "description"))
            for record in requirements
        ):
            raise ValueError("Requirements require explicit IDs and descriptions")
        if len({record["req_id"] for record in requirements}) != len(requirements):
            raise ValueError("Requirement IDs must be unique within a module")
        self.requirements = [
            RequirementContext(
                req_id       = r["req_id"],
                description  = r["description"],
                user_actions = r.get("user_actions", ""),
                preconditions= r.get("preconditions", ""),
                priority     = r.get("priority", "P1"),
                confidence   = r.get("confidence_score", 0.0),
                feature_name = r.get("feature_name", ""),
                expected_behavior = r.get("expected_behavior", ""),
                validation_error_handling = r.get("validation_error_handling", ""),
                confidence_reason = r.get("confidence_reason", ""),
                requires_visual_check = r.get("requires_visual_check", False),
                requires_api_check = r.get("requires_api_check", False),
            )
            for r in requirements
        ]

    def requirement_records(self) -> list[dict]:
        """Export complete oracles without losing fields at the generator boundary."""
        from schemas import Requirement
        if not self.requirements:
            raise ValueError("No requirement oracles available")
        if len({record.req_id for record in self.requirements}) != len(self.requirements):
            raise ValueError("Requirement IDs must be unique within a module")
        records = []
        for requirement in self.requirements:
            data = asdict(requirement)
            data["confidence_score"] = data.pop("confidence")
            records.append(Requirement.model_validate(data).model_dump(mode="json"))
        return records

    def set_dom(self, explorer_result: dict) -> None:
        self.dom = DOMContext(
            module            = self.module,
            stable_locators   = explorer_result.get("stable_locators", []),
            moderate_locators = explorer_result.get("moderate_locators", []),
            raw_snapshot      = explorer_result.get("full_ax_snapshot", ""),
            accessibility_gap = bool(explorer_result.get("accessibility_gap")),
            gap_report        = explorer_result.get("accessibility_gap", {}),
            pages_mapped      = list(explorer_result.keys()) if isinstance(explorer_result, dict) else [],
        )

    def set_generated_spec(self, pom_code: str, spec_code: str, attempt: int = 0) -> None:
        self.generation.pom_code          = pom_code
        self.generation.spec_code         = spec_code
        self.generation.generation_attempt = attempt

    def set_review_result(self, passed: bool, violations: list, warnings: list) -> None:
        self.review.passed           = passed
        self.review.violations       = violations
        self.review.warnings         = warnings
        self.review.review_attempt  += 1

    def set_execution_result(
        self,
        passed:           bool,
        error_trace:      str = "",
        playwright_output: str = "",
        screenshot_b64:   str = "",
        failure_category: str = "",
        dom_at_failure:   str = "",
        attempt:          int = 0,
    ) -> None:
        self.execution.passed            = passed
        self.execution.error_trace       = error_trace
        self.execution.playwright_output = playwright_output
        self.execution.screenshot_b64    = screenshot_b64
        self.execution.failure_category  = failure_category
        self.execution.dom_at_failure    = dom_at_failure
        self.execution.attempt           = attempt

    def add_healing_attempt(self, fixed_spec: str, outcome: str) -> None:
        self.healing.attempts.append({
            "attempt":    self.healing.current_attempt + 1,
            "fixed_spec": fixed_spec[:500],
            "outcome":    outcome,
            "timestamp":  time.strftime("%H:%M:%S"),
        })
        self.healing.current_attempt += 1
        self.healing.last_fixed_spec  = fixed_spec

    def build_healer_context(self) -> str:
        lines = []
        lines.append("=== ORIGINAL PRD REQUIREMENTS (from Analyst) ===")
        if self.requirements:
            for req in self.requirements:
                lines.append(f"[{req.req_id}] {req.description}")
                if req.user_actions:
                    lines.append(f"  User must: {req.user_actions}")
                lines.extend(self._oracle_lines(req))
        else:
            lines.append("No requirements extracted")

        lines.append("\n=== LIVE DOM WHEN TESTS WERE GENERATED (from Explorer) ===")
        if self.dom.stable_locators:
            for loc in self.dom.stable_locators[:20]:
                lines.append(f'[{loc.get("role")}] "{loc.get("name")}" -> {loc.get("playwright")}')
        else:
            lines.append("No stable locators found (accessibility gap)")

        if self.execution.dom_at_failure:
            lines.append("\n=== LIVE DOM WHEN TEST FAILED (from Auditor) ===")
            lines.append(self.execution.dom_at_failure[:2000])

        lines.append("\n=== BROKEN TEST CODE (from Surgeon) ===")
        lines.append(self.generation.spec_code[:3000])

        lines.append("\n=== EXACT FAILURE (from Auditor) ===")
        lines.append(f"Category: {self.execution.failure_category}")
        lines.append(f"Error: {self.execution.error_trace[:1000]}")

        if self.healing.attempts:
            lines.append("\n=== PREVIOUS HEALING ATTEMPTS (already tried) ===")
            for attempt in self.healing.attempts:
                lines.append(f"Attempt {attempt['attempt']}: {attempt['outcome']}")
            lines.append("DO NOT repeat approaches that already failed above.")

        if self.review.violations:
            lines.append("\n=== GATEKEEPER VIOLATIONS (rules you must not break) ===")
            for v in self.review.violations:
                lines.append(f"Rule {v.get('rule')} at line {v.get('line')}: {v.get('message')}")

        context_str = "\n".join(lines)
        from utils.naming import get_module_slug
        slug = get_module_slug(self.module)
        artifact_path(CONTEXT_DIR).mkdir(parents=True, exist_ok=True)
        (artifact_path(CONTEXT_DIR) / f"{slug}_healer_prompt.md").write_text(context_str, encoding="utf-8")
        return context_str

    def build_surgeon_context(self) -> str:
        lines = []
        lines.append("=== PRD REQUIREMENTS TO TEST ===")
        for req in self.requirements:
            lines.append(f"[{req.req_id}] {req.description}")
            if req.user_actions:
                lines.append(f"  Actions: {req.user_actions}")
            lines.extend(self._oracle_lines(req))

        lines.append("\n=== LIVE DOM - USE ONLY THESE LOCATORS ===")
        for loc in self.dom.stable_locators[:40]:
            lines.append(f'[{loc.get("role")}] "{loc.get("name")}" -> page.{loc.get("playwright")}')

        if self.dom.moderate_locators:
            lines.append("\nMODERATE (use only if stable not available):")
            for loc in self.dom.moderate_locators[:10]:
                lines.append(f'  "{loc.get("name")}" -> page.{loc.get("playwright")}')

        context_str = "\n".join(lines)
        from utils.naming import get_module_slug
        slug = get_module_slug(self.module)
        artifact_path(CONTEXT_DIR).mkdir(parents=True, exist_ok=True)
        (artifact_path(CONTEXT_DIR) / f"{slug}_surgeon_prompt.md").write_text(context_str, encoding="utf-8")
        return context_str

    @staticmethod
    def _oracle_lines(req: RequirementContext) -> list[str]:
        lines = [f"  Preconditions: {req.preconditions}",
                 f"  Expected behavior: {req.expected_behavior}" if req.expected_behavior
                 else "  Expected behavior: UNVERIFIED; no requirement oracle supplied",
                 f"  Validation/error handling: {req.validation_error_handling}"]
        return lines

    def save(self) -> None:
        owner = current_workspace()
        if owner and (self.run_id != owner.run_id or self.base_url != owner.target_url):
            raise ValueError("Pipeline context belongs to a different run or target")
        artifact_path(CONTEXT_DIR).mkdir(parents=True, exist_ok=True)
        path = self._context_path(self.module)
        path.write_text(json.dumps(self._to_dict(), indent=2), encoding="utf-8")

    def _to_dict(self) -> dict:
        return {
            "run_id":      self.run_id,
            "module":      self.module,
            "base_url":    self.base_url,
            "prd_path":    self.prd_path,
            "created_at":  self.created_at,
            "requirements": [asdict(requirement) for requirement in self.requirements],
            "dom": {"module": self.dom.module, "stable_locators": self.dom.stable_locators, "moderate_locators": self.dom.moderate_locators, "raw_snapshot": self.dom.raw_snapshot[:5000], "accessibility_gap": self.dom.accessibility_gap, "gap_report": self.dom.gap_report, "pages_mapped": self.dom.pages_mapped},
            "generation": {"pom_code": self.generation.pom_code[:10000], "spec_code": self.generation.spec_code[:10000], "generation_attempt": self.generation.generation_attempt, "sanitized": self.generation.sanitized},
            "review": {"passed": self.review.passed, "violations": self.review.violations, "warnings": self.review.warnings, "review_attempt": self.review.review_attempt},
            "execution": {"passed": self.execution.passed, "error_trace": self.execution.error_trace, "playwright_output": self.execution.playwright_output[:2000], "failure_category": self.execution.failure_category, "dom_at_failure": self.execution.dom_at_failure[:3000], "attempt": self.execution.attempt},
            "healing": {"attempts": self.healing.attempts, "current_attempt": self.healing.current_attempt, "converged": self.healing.converged},
            "final_status": self.final_status,
            "rtm_evidence": self.rtm_evidence,
        }

    @classmethod
    def _from_dict(cls, data: dict) -> "PipelineContext":
        ctx = cls(run_id=data.get("run_id", ""), module=data.get("module", ""), base_url=data.get("base_url", ""), prd_path=data.get("prd_path", ""), created_at=data.get("created_at", ""))
        ctx.requirements = [RequirementContext(**r) for r in data.get("requirements", [])]
        dom_data = data.get("dom", {})
        ctx.dom = DOMContext(module=dom_data.get("module", ctx.module), stable_locators=dom_data.get("stable_locators", []), moderate_locators=dom_data.get("moderate_locators", []), raw_snapshot=dom_data.get("raw_snapshot", ""), accessibility_gap=dom_data.get("accessibility_gap", False), gap_report=dom_data.get("gap_report", {}), pages_mapped=dom_data.get("pages_mapped", []))
        gen_data = data.get("generation", {})
        ctx.generation = GenerationContext(pom_code=gen_data.get("pom_code", ""), spec_code=gen_data.get("spec_code", ""), generation_attempt=gen_data.get("generation_attempt", 0), sanitized=gen_data.get("sanitized", False))
        rev_data = data.get("review", {})
        ctx.review = ReviewContext(passed=rev_data.get("passed", False), violations=rev_data.get("violations", []), warnings=rev_data.get("warnings", []), review_attempt=rev_data.get("review_attempt", 0))
        exec_data = data.get("execution", {})
        ctx.execution = ExecutionContext(passed=exec_data.get("passed", False), error_trace=exec_data.get("error_trace", ""), playwright_output=exec_data.get("playwright_output", ""), failure_category=exec_data.get("failure_category", ""), dom_at_failure=exec_data.get("dom_at_failure", ""), attempt=exec_data.get("attempt", 0))
        heal_data = data.get("healing", {})
        ctx.healing = HealingContext(attempts=heal_data.get("attempts", []), current_attempt=heal_data.get("current_attempt", 0), converged=heal_data.get("converged", False))
        ctx.final_status = data.get("final_status", "pending")
        ctx.rtm_evidence = data.get("rtm_evidence", {})
        return ctx

    @classmethod
    def _context_path(cls, module: str) -> Path:
        from utils.naming import get_module_slug
        slug = get_module_slug(module)
        return owned_state_path(artifact_path(CONTEXT_DIR) / f"{slug}_context.json")
