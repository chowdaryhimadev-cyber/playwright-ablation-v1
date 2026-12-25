"""

schemas.py - The single source of truth for all data contracts between agents.

An elite team defines these FIRST before writing any agent logic.

"""

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from engine.run_workspace import current_workspace, owned_state_path

from typing import Dict, List, Optional, Union, Literal, Annotated, Any

from enum import Enum



DISCOVERY_MAPPING_VERSION = 8

MAPPING_CONFIDENCE_THRESHOLD = 0.6

MappingConfidence = Annotated[float, Field(strict=True, ge=0.0, le=1.0, allow_inf_nan=False)]





class WorkflowActionDecision(BaseModel):

    """Only IDs may be selected; input text is resolved by the controller."""

    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["click", "hover", "type", "select", "press_key", "reload", "navigate_back", "stop", "gap"]

    observation_mode: Literal["interactive", "read_only"] = "interactive"

    evaluation_previous_goal: Literal["success", "failed", "unknown"] = "unknown"

    memory: str = ""

    goal_achieved: bool = False

    target_id: Optional[int] = None

    input_id: Optional[int] = None

    option_id: Optional[int] = None

    submit: bool = False

    intent_quote: str = ""

    reason: str = Field(min_length=1)

    outcome_ids: List[str] = Field(default_factory=list)





class MilestoneState(BaseModel):
    """Evidence-backed workflow milestone tracked during autonomous exploration."""

    id: str
    clause: str
    kind: Literal[
        "input",
        "toggle",
        "filter",
        "hover",
        "delete",
        "navigate",
        "add_cart",
        "submit",
        "generic",
    ] = "generic"
    expected_tokens: list[str] = Field(default_factory=list)
    status: Literal["pending", "satisfied"] = "pending"
    evidence: str = ""


class DialogState(BaseModel):
    """Structured evidence for a native browser dialog (alert/confirm/prompt) handled during exploration."""

    model_config = ConfigDict(extra="forbid", strict=True)

    dialog_type: Literal["alert", "confirm", "prompt", "beforeunload"] = "alert"
    message: str = ""
    handled: bool = True
    action: Literal["accept", "dismiss"] = "accept"
    prompt_text: Optional[str] = None


class WorkflowActionPlan(BaseModel):

    """Model selects an observed control, never executable code or a locator."""

    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["click", "hover", "type", "select", "press_key", "reload", "navigate_back", "handle_dialog", "stop", "gap"]

    observation_mode: Literal["interactive", "read_only"] = "interactive"

    evaluation_previous_goal: Literal["success", "failed", "unknown"] = "unknown"

    memory: str = ""

    goal_achieved: bool = False

    target_id: Optional[int] = None

    input_id: Optional[int] = None

    option_id: Optional[int] = None

    option_value: str = ""

    text: str = ""

    key: Optional[str] = None

    dialog_action: Optional[Literal["accept", "dismiss"]] = None

    prompt_text: Optional[str] = None

    credential_env: Optional[Literal['TEST_USERNAME', 'TEST_PASSWORD']] = None

    text_source: Literal["observed", "explicit"] = "observed"

    submit: bool = False

    intent_quote: str = ""

    reason: str = Field(min_length=1)

    outcome_ids: List[str] = Field(default_factory=list)





class NativeSelectOption(BaseModel):

    model_config = ConfigDict(extra="forbid", strict=True)

    value: str

    label: str

    disabled: bool

    selected: bool





class NativeSelectObservation(BaseModel):

    model_config = ConfigDict(extra="forbid", strict=True)

    native: bool

    options: List[NativeSelectOption]





class ControlSnapshot(BaseModel):

    model_config = ConfigDict(extra="forbid", strict=True)

    key: str

    tag: str

    input_type: str = ""

    role: str

    accessible_name: str = ""

    dom_value: str = ""

    selected_label: str = ""

    checked: Optional[bool] = None

    disabled: bool = False

    visible: bool = True

    container_role: str = ""

    container_name: str = ""

    role_index: int = Field(default=0, ge=0)

    aria_checked: Optional[str] = None

    aria_selected: Optional[str] = None

    aria_expanded: Optional[str] = None

    aria_pressed: Optional[str] = None

    aria_invalid: Optional[str] = None

    aria_valuetext: Optional[str] = None

    contenteditable: bool = False

    portal_trigger_key: Optional[str] = None

    portal_role: Optional[str] = None





class WorkflowActionObservation(BaseModel):

    model_config = ConfigDict(extra="forbid", strict=True)

    sequence: int = Field(ge=0)

    action: WorkflowActionPlan

    target: Dict[str, str]

    before_snapshot: str

    after_snapshot: str

    before_url: str

    after_url: str

    observed_at: str

    before_rendered: str = ""

    after_rendered: str = ""

    dialog_events: List[DialogState] = Field(default_factory=list)

    before_input_values: Dict[str, str] = Field(default_factory=dict)

    after_input_values: Dict[str, str] = Field(default_factory=dict)

    before_control_states: List[ControlSnapshot] = Field(default_factory=list)

    after_control_states: List[ControlSnapshot] = Field(default_factory=list)

    observed_wait_ms: int = 0

    transient_mutations: List[Dict[str, Any]] = Field(default_factory=list)

    network_fatal_errors: List[Dict[str, Any]] = Field(default_factory=list)

    network_warnings: List[Dict[str, Any]] = Field(default_factory=list)

    same_origin_mutations: List[Dict[str, Any]] = Field(default_factory=list)

    portal_containers: List[Dict[str, Any]] = Field(default_factory=list)

    scope_context: Optional[Dict[str, Any]] = None

    verified_locator: Optional[Dict[str, Any]] = None
    verified_assertion_anchors: Optional[List[Dict[str, Any]]] = None





class Priority(str, Enum):

    P0 = "P0"  # Critical path - must pass

    P1 = "P1"  # High priority

    P2 = "P2"  # Nice to have





class ModuleResult(str, Enum):

    """Honest, non-falsifiable terminal state for each module in the pipeline.

    

    Enterprise Rule: A module's status must NEVER be silently upgraded.

    If an agent exhausts its retries, the status is REPAIR_EXHAUSTED — not PASS.

    """

    PASSED           = "PASSED"            # All tests pass + PRD compliance verified

    FAILED_LOCATOR   = "FAILED_LOCATOR"    # Test failed due to broken/drifted locators

    FAILED_LOGIC     = "FAILED_LOGIC"      # Logic Auditor rejected test coverage

    FAILED_COMPILE   = "FAILED_COMPILE"    # Generated code failed syntax/compilation

    FAILED_APP_BUG   = "FAILED_APP_BUG"    # Actual application bug detected

    REPAIR_EXHAUSTED = "REPAIR_EXHAUSTED"  # Agent exhausted max repair attempts

    AGENT_ERROR      = "AGENT_ERROR"       # Agent crashed (NameError, ValidationError, etc.)

    SKIPPED          = "SKIPPED"           # Module skipped (low confidence, missing data)





class AgentExhaustionError(Exception):

    """Raised when an agent exhausts its maximum retry attempts for a module.

    

    This is a NON-FATAL error: it tags the specific module as REPAIR_EXHAUSTED

    and allows the batch to continue processing remaining modules.

    """

    def __init__(self, agent_name: str, module: str, attempts: int, last_error: str = ""):

        self.agent_name = agent_name

        self.module = module

        self.attempts = attempts

        self.last_error = last_error

        super().__init__(

            f"[{agent_name}] Exhausted {attempts} attempts on module '{module}'. "

            f"Last error: {last_error[:200]}"

        )





class Requirement(BaseModel):

    req_id: str = Field(..., min_length=1, description="Requirement ID: FR-<area>-<sequence>")

    feature_name: str = Field(..., description="Feature Name")

    description: str = Field(..., min_length=1, description="Description of the requirement")

    preconditions: str = Field(..., description="Preconditions before action")

    user_actions: str = Field(..., description="User Actions")

    expected_behavior: str = Field(..., min_length=1, description="Expected System Behavior")

    validation_error_handling: str = Field(..., description="Validation and Error Handling")

    priority: Priority = Field(default=Priority.P1)

    confidence_score: MappingConfidence = Field(default=0.0, description="Finite 0.0-1.0 mapping heuristic; missing means unverified")

    confidence_reason: str = Field(default="", description="Reason for the assigned confidence score")

    requires_visual_check: bool = Field(default=False, description="Flag indicating if this requirement needs a visual regression screenshot check")

    requires_api_check: bool = Field(default=False, description="Flag indicating if this requirement needs API backend validation")



# ── Advanced Zod-style Test Plan Schemas ─────────────────────────────────────

class TestStep(BaseModel):

    perform: Optional[str] = Field(None, description="Action to perform. For example: 'Click on the \"Submit\" button'.")

    expect: List[str] = Field(default_factory=list, description="Expected result of the action where appropriate. For example: 'The page should show the \"Thank you\" message'")



class TestCase(BaseModel):

    name: str = Field(..., description="The name of the test")

    file: str = Field(..., description="The file the test should be saved to, for example: 'tests/<suite-name>/<test-name>.spec.ts'.")

    steps: List[TestStep] = Field(default_factory=list)



class TestSuite(BaseModel):

    name: str = Field(..., description="The name of the suite")

    seedFile: str = Field(..., description="A seed file that was used to setup the page for testing.")

    tests: List[TestCase] = Field(default_factory=list)



class TestPlan(BaseModel):

    """Highly structured Test Plan enforcing Microsoft's planner pattern."""

    overview: str = Field(..., description="A brief overview of the application to be tested")

    suites: List[TestSuite] = Field(default_factory=list)

# ─────────────────────────────────────────────────────────────────────────────





class ScenarioMap(BaseModel):

    """The contract output of Agent A. Agent B consumes this to generate tests."""

    module: str = Field(..., description="URL path, e.g. /login")

    module_description: str = Field(..., description="What this module does")

    requirements: List[Requirement] = Field(..., min_length=1, description="List of strict requirements for this module based on SRS 3.1")

    steps: List[str] = Field(..., description="Ordered interaction steps for the module")

    locators: Union[List, Dict] = Field(

        default_factory=list, description="Named locators or list of locator objects"

    )

    assertion: str = Field(..., description="The exact expected outcome per PRD")

    seed_file: str = Field(default="tests/seed.spec.ts", description="Path to the seed test file providing setup logic")

    confidence: MappingConfidence = Field(

        default=0.0,

        description="Finite 0.0-1.0 extraction heuristic; missing means unverified."

    )

    test_plan: Optional[TestPlan] = Field(default=None, description="Structured planner test cases for this scenario.")

    exploration_mode: Literal["mapped", "deferred_workflow"] = "mapped"

    deferred_obligations: List[str] = Field(default_factory=list)



    @model_validator(mode="after")

    def unique_requirement_ids(self):

        if len({requirement.req_id for requirement in self.requirements}) != len(self.requirements):

            raise ValueError("Requirement IDs must be unique within a module")

        return self













class DiscoveryGap(BaseModel):

    model_config = ConfigDict(extra="forbid")

    module: str = Field(min_length=1)

    reason: str = Field(min_length=1)

    scenario: Optional[ScenarioMap] = None





class DiscoveryOutput(BaseModel):

    """Output schema for the Surgeon's discovery workers (Happy/Chaos)."""

    thought_process: str = Field(..., description="Map each requirement to actions based on the live DOM tree.")

    tests: list[dict] = Field(..., description="Array of intermediate JSON tests with actions to be verified by Arbiter.")



class SurgeonOutput(BaseModel):

    """The structured tool-calling schema enforced on Agent B (Surgeon).

    This strictly decouples reasoning from the raw code output.

    """

    thought_process: str = Field(..., description="Step-by-step reasoning on how to build the requested locators and assertions.")

    pom_code: str = Field(..., description="The exact, valid TypeScript Page Object Model (POM) code mapping the live DOM elements.")

    playwright_code: str = Field(..., description="The exact, valid TypeScript Playwright test code (.spec.ts) using the POM class.")



class GeneratedScript(BaseModel):

    """Output of Agent B code generation step."""

    module: str

    page_object_path: str     # e.g. output/pages/LoginPage.ts

    page_object_code: str

    spec_path: str            # e.g. output/tests/login.spec.ts

    spec_code: str





class LocatorCheckResult(BaseModel):

    """Result of Agent C checking a single locator."""

    name: str

    selector: str

    found: bool

    actual_count: int = 0





class AuditReport(BaseModel):

    """The contract output of Agent C. Agent B consumes this to patch scripts."""

    module: str

    passed: bool

    results: List[LocatorCheckResult] = Field(default_factory=list)

    failed_locators: List[str] = Field(default_factory=list)

    target_symbol: Optional[str] = None

    target_file: Optional[str] = None

    html_context: Optional[str] = None

    error_trace: Optional[str] = None  # Full stack trace from Playwright test execution

    screenshot_base64: Optional[str] = None  # Multimodal feedback

    reason: str = ""

    attempt: int = 1





class PipelineState(BaseModel):

    """Persisted pipeline state — allows resuming from crash."""

    scenario_maps: List[ScenarioMap] = Field(default_factory=list)

    generated_scripts: List[GeneratedScript] = Field(default_factory=list)

    audit_reports: List[AuditReport] = Field(default_factory=list)

    current_attempt: int = 0

    completed_modules: List[str] = Field(default_factory=list)

    failed_modules: List[str] = Field(default_factory=list)





# --- V5 HARDENED STATE MACHINE SCHEMAS ---

from typing import Dict, List, Optional, Any, Union, Tuple, Any

from datetime import datetime, timezone

from pathlib import Path

import json

import os

import uuid

from pydantic import BaseModel, Field

from enum import Enum





class LifecycleStatus(str, Enum):

    UNEXPLORED = "UNEXPLORED"

    EXPLORED   = "EXPLORED"

    GENERATED  = "GENERATED"

    TESTED     = "TESTED"

    PASSED     = "PASSED"

    FAILED     = "FAILED"

    HEALED     = "HEALED"

    PR_GENERATED = "PR_GENERATED"

    ESCALATED  = "ESCALATED"

    SKIPPED    = "SKIPPED"



    @classmethod

    def _missing_(cls, value):

        if isinstance(value, str):

            val_upper = value.upper()

            if val_upper == "PENDING":

                return cls.UNEXPLORED

            for member in cls:

                if member.value == val_upper:

                    return member

        return None



class QualificationStatus(str, Enum):

    """

    Two-zone test qualification status (verify-before-promote state boundary).

    Separates pre-certification qualification failures from post-certification regression healing.

    """

    DRAFT           = "DRAFT"

    PROBATION       = "PROBATION"

    CAPABILITY_GAP  = "CAPABILITY_GAP"

    UNVERIFIED_FAIL = "UNVERIFIED_FAIL"

    CERTIFIED       = "CERTIFIED"

    QUARANTINED     = "QUARANTINED"





class GoldenBaseline(BaseModel):

    """

    Immutable certified test baseline payload (etalon).

    Persisted exclusively when a newly synthesized test passes complete qualification.

    """

    baseline_hash: str

    certified_at: str

    consecutive_clean_runs: int = Field(default=0, ge=0)

    locator_snapshots: Dict[str, Any] = Field(default_factory=dict)

    leaf_action_receipts: List[Dict[str, Any]] = Field(default_factory=list)

    verified_assertions: List[str] = Field(default_factory=list)





class CertifiedTestCase(BaseModel):

    """Type-narrowed test case allowed to enter Self-Healing or PR Incident Engines."""

    module: str

    qualification_status: Literal[QualificationStatus.CERTIFIED] = QualificationStatus.CERTIFIED

    golden_baseline: GoldenBaseline

    pom_path: str

    spec_path: str





class VerifyBeforePromoteGate:

    """

    Enforces verify-before-promote boundary between qualification and healing.

    1. Rejects promotion if any required leaf action failed or missing-element occurred (Skyvern #9315).

    2. Rejects promotion if post-condition assertions are 0 or failed.

    3. Requires n consecutive clean runs (burn-in qualification).

    4. Produces immutable GoldenBaseline.

    """

    @staticmethod

    def evaluate_promotion(

        module: str,

        execution_results: List["TestExecutionResultsModel"],

        leaf_action_receipts: List[Dict[str, Any]],

        pom_path: str,

        spec_path: str,

        required_clean_runs: int = 1,

    ) -> Tuple[QualificationStatus, Optional[GoldenBaseline], str]:

        import hashlib

        from datetime import datetime, timezone



        if not execution_results:

            return QualificationStatus.DRAFT, None, "No execution runs provided"



        for act in leaf_action_receipts:

            if not act.get("executed", False) or act.get("failed_missing_element", False):

                return QualificationStatus.CAPABILITY_GAP, None, f"Leaf action failed or element missing: {act.get('action')}"



        clean_runs = 0

        verified_assertions = []

        for res in execution_results:

            if not res.passed or res.exit_code != 0 or res.assertions_executed <= 0 or res.runner_error:

                return QualificationStatus.PROBATION, None, f"Execution run failed or unverified (exit={res.exit_code}, assertions={res.assertions_executed})"

            clean_runs += 1

            if res.evidence_paths:

                verified_assertions.extend(res.evidence_paths)



        if clean_runs < required_clean_runs:

            return QualificationStatus.PROBATION, None, f"Burn-in incomplete: {clean_runs}/{required_clean_runs} clean runs"



        h = hashlib.sha256()

        if os.path.exists(pom_path):

            with open(pom_path, "rb") as pf:

                h.update(pf.read())

        if os.path.exists(spec_path):

            with open(spec_path, "rb") as sf:

                h.update(sf.read())

        baseline_hash = h.hexdigest()



        golden = GoldenBaseline(

            baseline_hash=baseline_hash,

            certified_at=datetime.now(timezone.utc).isoformat(),

            consecutive_clean_runs=clean_runs,

            leaf_action_receipts=leaf_action_receipts,

            verified_assertions=verified_assertions,

        )

        return QualificationStatus.CERTIFIED, golden, "Promoted to CERTIFIED with golden baseline"







class TriageCategory(str, Enum):

    LOCATOR_BREAK  = "LOCATOR_BREAK"

    ENV_ISSUE      = "ENV_ISSUE"

    PRODUCT_BUG    = "PRODUCT_BUG"

    DESIGN_FLAW    = "DESIGN_FLAW"

    FAILED_COMPILE = "FAILED_COMPILE"

    AST_GATEKEEPER_FAIL = "AST_GATEKEEPER_FAIL"

    API_ERROR      = "API_ERROR"

    NAVIGATION_DRIFT = "NAVIGATION_DRIFT"

    PASSED         = "PASSED"

    UNKNOWN        = "UNKNOWN"



    @classmethod

    def _missing_(cls, value):

        if isinstance(value, str):

            val_upper = value.upper()

            for member in cls:

                if member.value == val_upper:

                    return member

        return cls.UNKNOWN





class StageState(BaseModel):

    status: str = Field(default="pending")  # pending, complete, failed, blocked, skipped

    retry_count: int = Field(default=0)

    max_retries: int = Field(default=2)

    error_log: Optional[str] = None

    failed_at: Optional[str] = None





class GeneratedFilesModel(BaseModel):

    pom_file: str = Field(..., description="Relative path to generated POM file")

    spec_file: str = Field(..., description="Relative path to generated spec file")





class GenerationBindingModel(BaseModel):

    model_config = ConfigDict(extra="forbid")

    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    pom_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    spec_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")





class AstValidationModel(BaseModel):

    exit_code: int = Field(default=0)

    passed: bool = Field(default=True)

    attempts: int = Field(default=1)

    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())





class TestExecutionResultsModel(BaseModel):

    exit_code: int = Field(default=1)

    passed: bool = Field(default=False)

    test_count: int = Field(default=0)

    pass_count: int = Field(default=0)

    fail_count: int = Field(default=0)

    duration_s: float = Field(default=0.0)

    raw_logs: Optional[str] = None

    # Legacy records deliberately lack attestation and cannot establish a verified pass.

    run_id: Optional[str] = None

    assertions_executed: int = Field(default=0, ge=0)

    skip_count: int = Field(default=0, ge=0)

    evidence_paths: List[str] = Field(default_factory=list)

    runner_error: Optional[str] = None

    unverified_count: int = Field(default=0, ge=0)

    runner_exit_code: Optional[int] = None

    cleanup_plan_path: Optional[str] = None

    cleanup_evidence_path: Optional[str] = None





class ApiFixtureModel(BaseModel):

    fixture_id: str = Field(..., description="Unique ID for this API fixture (e.g. seed_user)")

    entity_name: str = Field(..., description="Logical entity type, e.g. user, item, order")

    setup_endpoint: str = Field(..., description="Relative API endpoint for setup, e.g. /api/users")

    setup_method: str = Field(default="POST", description="HTTP method for setup (POST, PUT)")

    setup_payload: Dict[str, Any] = Field(default_factory=dict, description="Payload template with {{RUN_ID}} support")

    id_field: str = Field(default="id", description="JSON field in response holding the created record ID")

    teardown_endpoint: Optional[str] = Field(default=None, description="Relative API endpoint for teardown, e.g. /api/users")

    teardown_method: str = Field(default="DELETE", description="HTTP method for teardown (DELETE)")

    verification_endpoint: Optional[str] = Field(

        default=None, description="Declared GET resource endpoint; {id} is replaced with the actual returned ID",

    )

    absence_statuses: List[Literal[404, 410]] = Field(default_factory=lambda: [404, 410], min_length=1,

                                      description="HTTP statuses attesting absence after a matching presence probe")

    isolated: bool = Field(default=True, description="Whether this fixture is strictly scoped per test worker")





class TeardownHookModel(BaseModel):

    hook_id: str = Field(..., description="Unique hook identifier")

    endpoint: str = Field(..., description="API endpoint for cleanup call")

    method: str = Field(default="DELETE", description="HTTP method (DELETE)")

    entity_id: Optional[str] = Field(default=None, description="ID of entity to delete")

    executed: bool = Field(default=False, description="Whether this teardown hook has been executed")

    success: Optional[bool] = Field(default=None, description="Whether teardown call succeeded (2xx)")

    error: Optional[str] = Field(default=None, description="Error message if teardown failed")





class TriageEntryModel(BaseModel):

    stage: str = Field(..., description="Pipeline stage where failure occurred")

    category: TriageCategory = Field(default=TriageCategory.UNKNOWN)

    error: str = Field(..., description="Sanitized error description or trace")

    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())





class RunOwnedModel(BaseModel):

    run_id: Optional[str] = None

    target_url: Optional[str] = None



    def bind_owner(self) -> None:

        owner = current_workspace()

        if owner is not None:

            if self.run_id not in (None, owner.run_id) or self.target_url not in (None, owner.target_url):

                raise ValueError("Contract belongs to a different run or target")

            self.run_id, self.target_url = owner.run_id, owner.target_url





class HandoffContract(RunOwnedModel):

    """

    Authoritative single-source-of-truth state machine contract for each module.

    Persisted to qa-artifacts/<module_slug>_handoff.json.

    """

    module: str = Field(..., description="Target route URL or path (e.g. /login)")

    module_slug: str = Field(default="", description="Canonical sanitized slug (e.g. login)")

    target_url: Optional[str] = Field(default=None, description="The base application URL this contract was explored against")

    status: LifecycleStatus = Field(default=LifecycleStatus.UNEXPLORED)



    # Perception / Explorer Layer

    stable_locators: List[Dict[str, Any]] = Field(default_factory=list)

    moderate_locators: List[Dict[str, Any]] = Field(default_factory=list)

    dom_observation: Dict[str, Any] = Field(default_factory=dict)

    full_ax_snapshot: Optional[str] = None

    steps: List[str] = Field(default_factory=list)



    # Enterprise-Grade Perception Extensions (Phase 2)

    # volatile_locators: locators whose names are content-volatile (story titles,

    #   prices, counters, timestamps). Excluded from Surgeon input to prevent

    #   brittle tests. Written by locator_volatility.py classifier.

    volatile_locators: List[Dict[str, Any]] = Field(

        default_factory=list,

        description="Content-volatile locators excluded from test generation"

    )

    # shadow_dom_locators: locators extracted from shadow DOM roots and iframes

    #   using pierce/ prefix. Merged into stable_locators by FlowExplorer.

    shadow_dom_locators: List[Dict[str, Any]] = Field(

        default_factory=list,

        description="Locators found inside shadow DOM roots and iframes"

    )

    # active_modal_detected: flag indicating if a dialog or modal overlay was active upon page load

    active_modal_detected: bool = Field(

        default=False,

        description="Whether a dialog or modal overlay was active upon navigation"

    )

    # prerequisite_actions: causal chain recorded by the Hover Sweep Protocol.

    # Each entry records an interaction that MUST be performed before a target

    # element becomes visible/interactive. The Surgeon reads this to generate

    # deterministic hover() commands before click() commands in the spec file.

    # Schema per entry:

    # {

    #   "target": "Quick View",          # The element being revealed

    #   "role": "button",

    #   "prerequisite_action": {

    #     "type": "hover",               # hover | scroll | click | focus

    #     "semantic_locator": "getByRole('listitem').first()"

    #   }

    # }

    prerequisite_actions: List[Dict[str, Any]] = Field(

        default_factory=list,

        description="Causal interaction chains discovered by Hover Sweep — hover/scroll prereqs before target elements"

    )





    # Synthesis / Codegen Layer

    generated_files: Optional[GeneratedFilesModel] = None

    generation_binding: Optional[GenerationBindingModel] = None

    ast_validation: Optional[AstValidationModel] = None



    # Runtime / Audit Layer

    test_results: Optional[TestExecutionResultsModel] = None



    # Per-stage execution state tracking

    explore: StageState = Field(default_factory=StageState)

    implement: StageState = Field(default_factory=StageState)

    execute: StageState = Field(default_factory=StageState)

    testcases: StageState = Field(default_factory=StageState)



    # Locators and failure triage

    locators: Dict[str, Any] = Field(default_factory=dict)

    triage_queue: List[Union[TriageEntryModel, Dict[str, Any]]] = Field(default_factory=list)

    accessibility_gap: Optional[Dict[str, Any]] = None



    # Hybrid API Fixtures & Data Teardown Harness (Phase 2)

    api_fixtures: List[ApiFixtureModel] = Field(default_factory=list, description="Fast API pre-seeding fixtures")

    teardown_hooks: List[TeardownHookModel] = Field(default_factory=list, description="Guaranteed teardown hooks to prevent database pollution")

    visual_targets: List[Dict[str, Any]] = Field(default_factory=list, description="Extracted visual targets from Dual-Channel Perception")

    precondition_actions: List[Dict[str, Any]] = Field(default_factory=list, description="Ordered interactive trigger actions required before interacting with revealed locators")



    # Dynamic Action-Perception Multi-State Flow Extensions

    interactive_flows: List[Dict[str, Any]] = Field(

        default_factory=list,

        description="Discovered interactive sub-state flows (e.g. tabs, accordion panels, sub-views)"

    )

    multi_state_snapshots: Dict[str, str] = Field(

        default_factory=dict,

        description="Keyed snapshots for each discovered sub-state view (e.g. {'billing': '...', 'settings': '...'}"

    )



    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())



    _base_dir: Optional[Path] = PrivateAttr(default=None)



    def __init__(self, **data):

        if "module" in data and not data.get("module_slug"):

            try:

                from utils.naming import get_module_slug

                data["module_slug"] = get_module_slug(data["module"])

            except Exception:

                data["module_slug"] = data["module"].strip("/").replace("/", "_") or "home"

        super().__init__(**data)



    @property

    def error_log(self) -> Optional[str]:

        """Convenience accessor to the latest stage error log."""

        return (

            (self.execute.error_log if self.execute else None)

            or (self.implement.error_log if self.implement else None)

            or (self.explore.error_log if self.explore else None)

        )



    @classmethod

    def load(cls, module_or_path: Union[str, Path], base_dir: Union[str, Path] = "qa-artifacts") -> Optional["HandoffContract"]:

        base_dir = owned_state_path(base_dir)

        path = Path(module_or_path)

        if not path.suffix:

            from utils.naming import get_handoff_path

            path = get_handoff_path(str(module_or_path), base_dir=base_dir)

        elif not path.exists() and not str(path).startswith(str(base_dir)):

            from utils.naming import get_handoff_path

            path = get_handoff_path(str(module_or_path), base_dir=base_dir)



        path = owned_state_path(path)

        # 1. Attempt SQLite State DB load first (Option A & C)

        try:

            from engine.db_state import get_state_db

            db_target_dir = Path(base_dir) if base_dir else (path.parent if path.suffix else Path("qa-artifacts"))

            db_path = db_target_dir / "qa_state.db"

            if db_path.exists():

                sqlite_data = get_state_db(db_path).load_handoff(str(module_or_path))

                if sqlite_data:

                    inst = cls(**sqlite_data)

                    inst.bind_owner()

                    inst._base_dir = db_target_dir

                    return inst

        except Exception:

            pass



        if not path.exists():

            return None

        try:

            data = json.loads(path.read_text(encoding="utf-8"))

            inst = cls(**data)

            inst.bind_owner()

            inst._base_dir = Path(base_dir) if base_dir else path.parent

            return inst

        except Exception:

            return None



    def save(self, path_or_dir: Optional[Union[str, Path]] = None, base_dir: Optional[Union[str, Path]] = None) -> Path:

        self.bind_owner()

        from utils.naming import get_handoff_path

        target_dir = base_dir or path_or_dir or self._base_dir

        if target_dir is None:

            target_path = get_handoff_path(self.module)

        else:

            p = Path(target_dir)

            if p.suffix == ".json":

                target_path = p

                self._base_dir = p.parent

            else:

                target_path = get_handoff_path(self.module, base_dir=p)

                self._base_dir = p



        target_path = owned_state_path(target_path)

        self._base_dir = target_path.parent

        target_path.parent.mkdir(parents=True, exist_ok=True)

        self.updated_at = datetime.now(timezone.utc).isoformat()



        temp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")

        dump_data = self.model_dump() if hasattr(self, "model_dump") else self.dict()

        temp_path.write_text(json.dumps(dump_data, indent=2, default=str), encoding="utf-8")

        os.replace(temp_path, target_path)



        # 2. ACID SQLite State Machine Persistence (Option A & C)

        try:

            from engine.db_state import get_state_db

            db_path = target_path.parent / "qa_state.db"

            get_state_db(db_path).save_handoff(dump_data)

        except Exception:

            if current_workspace() is not None:

                raise



        return target_path



    def mark_passed(self) -> None:

        """

        Atomically transitions this contract to PASSED.

        Clears all stale failure data to prevent contaminating reports.

        This is the ONLY way to set PASSED status.

        """

        self.status = LifecycleStatus.PASSED

        if self.execute:

            self.execute.status = "complete"

            self.execute.error_log = None

            self.execute.failed_at = None

        if self.implement:

            self.implement.error_log = None

            self.implement.failed_at = None

        if self.explore:

            self.explore.error_log = None

            self.explore.failed_at = None

        self.triage_queue = []

        self.save()



    def record_failure(self, stage: str, category: TriageCategory, error_msg: str) -> None:

        now_iso = datetime.now(timezone.utc).isoformat()

        self.status = LifecycleStatus.FAILED



        st = getattr(self, stage, None)

        if isinstance(st, StageState):

            st.status = "failed"

            st.failed_at = now_iso

            st.error_log = error_msg[:1000]

            st.retry_count += 1



        self.triage_queue.append(TriageEntryModel(

            stage=stage,

            category=category,

            error=error_msg[:1000],

            timestamp=now_iso,

        ))





class JourneyActionType(str, Enum):

    NAVIGATE = "NAVIGATE"

    CLICK = "CLICK"

    FILL = "FILL"

    ASSERT = "ASSERT"





class AssertionProvenance(str, Enum):

    EXPLICIT_INTENT = "EXPLICIT_INTENT"

    GENERAL_PROPERTY = "GENERAL_PROPERTY"

    OBSERVED_BASELINE = "OBSERVED_BASELINE"





class JourneyTransition(BaseModel):

    step_number: int = Field(..., description="1-indexed sequence number of the step in the journey")

    from_state: str = Field(..., description="Starting UI state label (e.g., GuestHome, LoginModal)")

    to_state: str = Field(..., description="Target UI state label (e.g., DashboardView, ErrorPrompt)")

    module: str = Field(..., description="Module route where this transition occurs (e.g., '/', '/dashboard.html')")

    action_type: JourneyActionType = Field(default=JourneyActionType.CLICK)

    locator: Optional[Dict[str, Any]] = Field(default=None, description="Semantic locator used for interaction")

    input_value: Optional[str] = Field(default=None, description="Input data for fill actions (dynamic/env-driven)")

    description: str = Field(..., description="Human-readable description of what this step does")

    postconditions: List[str] = Field(default_factory=list, description="Assertions verified after this step (e.g. toHaveURL, toBeVisible)")

    postcondition_provenance: Dict[str, AssertionProvenance] = Field(

        default_factory=dict,

        description="Provenance keyed by the exact postcondition; omitted origins remain unverified",

    )





class JourneyGraphContract(RunOwnedModel):

    """

    Authoritative state machine contract for a cross-module user journey.

    Persisted to qa-artifacts/journeys/<journey_slug>_journey_handoff.json.

    """

    journey_id: str = Field(..., description="Unique slug for the journey, e.g. auth_to_dashboard")

    title: str = Field(..., description="Descriptive title of the user journey")

    description: str = Field(default="", description="Detailed narrative of what this user journey accomplishes")

    initial_module: str = Field(..., description="Entrypoint module route (e.g., '/')")

    participating_modules: List[str] = Field(default_factory=list, description="All module routes involved in this flow")

    transitions: List[JourneyTransition] = Field(default_factory=list, description="Ordered state transitions")

    status: LifecycleStatus = Field(default=LifecycleStatus.UNEXPLORED)

    spec_file: Optional[str] = Field(default=None, description="Relative path to generated .journey.spec.ts file")

    test_results: Optional[TestExecutionResultsModel] = Field(default=None)

    triage_queue: List[Union[TriageEntryModel, Dict[str, Any]]] = Field(default_factory=list)

    api_fixtures: List[ApiFixtureModel] = Field(default_factory=list, description="Fast API pre-seeding fixtures for journey")

    teardown_hooks: List[TeardownHookModel] = Field(default_factory=list, description="Guaranteed teardown hooks for journey data")

    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())



    _base_dir: Optional[Path] = PrivateAttr(default=None)



    def save(self, base_dir: Optional[Union[str, Path]] = None) -> Path:

        self.bind_owner()

        target_dir = owned_state_path(base_dir or self._base_dir or "qa-artifacts/journeys")

        self._base_dir = target_dir

        target_dir.mkdir(parents=True, exist_ok=True)

        target_path = owned_state_path(target_dir / f"{self.journey_id}_journey_handoff.json")

        self.updated_at = datetime.now(timezone.utc).isoformat()

        dump_data = self.model_dump() if hasattr(self, "model_dump") else self.dict()

        temp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")

        temp_path.write_text(json.dumps(dump_data, indent=2, default=str), encoding="utf-8")

        os.replace(temp_path, target_path)

        return target_path



    def record_failure(self, stage: str, category: TriageCategory, error: str) -> None:

        entry = TriageEntryModel(

            stage=stage,

            category=category,

            error=error[:500],

        )

        self.triage_queue.append(entry)

        self.save(base_dir=self._base_dir)



    @classmethod

    def load(cls, journey_id_or_path: Union[str, Path], base_dir: Union[str, Path] = "qa-artifacts/journeys") -> Optional["JourneyGraphContract"]:

        p = Path(journey_id_or_path)

        base_dir = owned_state_path(base_dir)

        if not p.suffix:

            p = Path(base_dir) / f"{journey_id_or_path}_journey_handoff.json"

        p = owned_state_path(p)

        if not p.exists():

            return None

        try:

            data = json.loads(p.read_text(encoding="utf-8"))

            inst = cls(**data)

            inst.bind_owner()

            inst._base_dir = Path(base_dir) if base_dir else p.parent

            return inst

        except Exception:

            return None





class ChaosCategory(str, Enum):

    BOUNDARY_FUZZING = "BOUNDARY_FUZZING"

    NETWORK_CHAOS = "NETWORK_CHAOS"

    RACE_CONDITION = "RACE_CONDITION"





class ChaosScenarioModel(BaseModel):

    scenario_id: str = Field(..., description="Unique slug for this chaos scenario")

    category: ChaosCategory = Field(..., description="Type of chaos testing vector")

    module: str = Field(..., description="Target module route")

    target_locator: Optional[Dict[str, Any]] = Field(default=None, description="Semantic locator target from live AX tree")

    fuzz_vector: Optional[str] = Field(default=None, description="Boundary input value or fault vector")

    description: str = Field(..., description="Narrative explanation of the chaos test")

    expected_resilience: str = Field(

        default="Application handles input gracefully, displays validation feedback or retains DOM stability without crashing",

        description="Expected graceful resilience behavior"

    )





class AdversarialContract(RunOwnedModel):

    """

    Authoritative state machine contract for module adversarial & chaos stress testing.

    Persisted to qa-artifacts/adversarial/<module_slug>_adversarial_handoff.json.

    """

    contract_id: str = Field(..., description="Unique ID for this adversarial contract, e.g. adv_home")

    module: str = Field(..., description="Target module route, e.g. '/' or '/dashboard.html'")

    module_slug: str = Field(..., description="Normalized slug for the module")

    scenarios: List[ChaosScenarioModel] = Field(default_factory=list, description="Synthesized chaos test scenarios")

    status: LifecycleStatus = Field(default=LifecycleStatus.UNEXPLORED)

    spec_file: Optional[str] = Field(default=None, description="Path to generated .adversarial.spec.ts file")

    test_results: Optional[TestExecutionResultsModel] = Field(default=None)

    triage_queue: List[Union[TriageEntryModel, Dict[str, Any]]] = Field(default_factory=list)

    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())



    _base_dir: Optional[Path] = PrivateAttr(default=None)



    def save(self, base_dir: Optional[Union[str, Path]] = None) -> Path:

        self.bind_owner()

        target_dir = owned_state_path(base_dir or self._base_dir or "qa-artifacts/adversarial")

        self._base_dir = target_dir

        target_dir.mkdir(parents=True, exist_ok=True)

        target_path = owned_state_path(target_dir / f"{self.module_slug}_adversarial_handoff.json")

        self.updated_at = datetime.now(timezone.utc).isoformat()

        dump_data = self.model_dump() if hasattr(self, "model_dump") else self.dict()

        temp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")

        temp_path.write_text(json.dumps(dump_data, indent=2, default=str), encoding="utf-8")

        os.replace(temp_path, target_path)

        return target_path



    def record_failure(self, stage: str, category: TriageCategory, error: str) -> None:

        entry = TriageEntryModel(

            stage=stage,

            category=category,

            error=error[:500],

        )

        self.triage_queue.append(entry)

        self.save(base_dir=self._base_dir)



    @classmethod

    def load(cls, slug_or_path: Union[str, Path], base_dir: Union[str, Path] = "qa-artifacts/adversarial") -> Optional["AdversarialContract"]:

        p = Path(slug_or_path)

        base_dir = owned_state_path(base_dir)

        if not p.suffix:

            p = Path(base_dir) / f"{slug_or_path}_adversarial_handoff.json"

        p = owned_state_path(p)

        if not p.exists():

            return None

        try:

            data = json.loads(p.read_text(encoding="utf-8"))

            inst = cls(**data)

            inst.bind_owner()

            inst._base_dir = Path(base_dir) if base_dir else p.parent

            return inst

        except Exception:

            return None





class VisualTargetType(str, Enum):

    CANVAS_REGION = "CANVAS_REGION"

    SVG_ICON = "SVG_ICON"

    UNLABELLED_BUTTON = "UNLABELLED_BUTTON"

    INTERACTIVE_AREA = "INTERACTIVE_AREA"

    CUSTOM_CONTROL = "CUSTOM_CONTROL"





class VisualTargetModel(BaseModel):

    target_id: str = Field(..., description="Unique visual mark identifier, e.g. mark_1")

    target_type: VisualTargetType = Field(default=VisualTargetType.INTERACTIVE_AREA)

    label_number: int = Field(..., description="1-indexed Set-of-Marks label number")

    bounding_box: Dict[str, float] = Field(..., description="Bounding box with x, y, width, height in pixels")

    center_point: Dict[str, float] = Field(..., description="Calculated center coordinate x, y")

    visual_description: str = Field(default="", description="Visual summary or contextual tag of this element")

    suggested_action: str = Field(default="click", description="Suggested interaction: click, hover, drag, verify")

    fallback_selector: Optional[str] = Field(default=None, description="CSS or tag hint if available, e.g. canvas, svg")





class VisualPerceptionContract(RunOwnedModel):

    """

    Authoritative state machine contract for Dual-Channel Visual Perception.

    Persisted to qa-artifacts/visual/<module_slug>_visual_handoff.json.

    """

    contract_id: str = Field(..., description="Unique ID for this visual contract, e.g. vis_home")

    module: str = Field(..., description="Target module route, e.g. '/' or '/dashboard.html'")

    module_slug: str = Field(..., description="Normalized slug for the module")

    screenshot_path: Optional[str] = Field(default=None, description="Path to raw baseline viewport screenshot")

    marked_screenshot_path: Optional[str] = Field(default=None, description="Path to Set-of-Marks annotated image")

    visual_targets: List[VisualTargetModel] = Field(default_factory=list, description="Extracted visual targets")

    gaps_detected: int = Field(default=0, description="Count of interactive elements absent from semantic AX tree")

    status: LifecycleStatus = Field(default=LifecycleStatus.UNEXPLORED)

    spec_file: Optional[str] = Field(default=None, description="Path to generated .visual.spec.ts file")

    test_results: Optional[TestExecutionResultsModel] = Field(default=None)

    triage_queue: List[Union[TriageEntryModel, Dict[str, Any]]] = Field(default_factory=list)

    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())



    _base_dir: Optional[Path] = PrivateAttr(default=None)



    def save(self, base_dir: Optional[Union[str, Path]] = None) -> Path:

        self.bind_owner()

        target_dir = owned_state_path(base_dir or self._base_dir or "qa-artifacts/visual")

        self._base_dir = target_dir

        target_dir.mkdir(parents=True, exist_ok=True)

        target_path = owned_state_path(target_dir / f"{self.module_slug}_visual_handoff.json")

        self.updated_at = datetime.now(timezone.utc).isoformat()

        dump_data = self.model_dump() if hasattr(self, "model_dump") else self.dict()

        temp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")

        temp_path.write_text(json.dumps(dump_data, indent=2, default=str), encoding="utf-8")

        os.replace(temp_path, target_path)

        return target_path



    def record_failure(self, stage: str, category: TriageCategory, error: str) -> None:

        entry = TriageEntryModel(

            stage=stage,

            category=category,

            error=error[:500],

        )

        self.triage_queue.append(entry)

        self.save(base_dir=self._base_dir)



    @classmethod

    def load(cls, slug_or_path: Union[str, Path], base_dir: Union[str, Path] = "qa-artifacts/visual") -> Optional["VisualPerceptionContract"]:

        p = Path(slug_or_path)

        base_dir = owned_state_path(base_dir)

        if not p.suffix:

            p = Path(base_dir) / f"{slug_or_path}_visual_handoff.json"

        p = owned_state_path(p)

        if not p.exists():

            return None

        try:

            data = json.loads(p.read_text(encoding="utf-8"))

            inst = cls(**data)

            inst.bind_owner()

            inst._base_dir = Path(base_dir) if base_dir else p.parent

            return inst

        except Exception:

            return None





class FailureRootCause(str, Enum):

    """Categorization of test execution failure root causes."""

    LOCATOR_DRIFT = "LOCATOR_DRIFT"              # Target element text/attributes changed in live DOM

    MODAL_INTERCEPTION = "MODAL_INTERCEPTION"    # Click intercepted by dialog/overlay/cookie banner

    TIMING_ASYNCHRONY = "TIMING_ASYNCHRONY"      # Hydration/network delay, requires waitForLoadState

    PRD_SPEC_DRIFT = "PRD_SPEC_DRIFT"            # PRD requirement absent from live application DOM

    APPLICATION_DEFECT = "APPLICATION_DEFECT"    # 5xx server crash, uncaught runtime exception

    ENVIRONMENT_FAULT = "ENVIRONMENT_FAULT"      # Network timeout, DNS failure, server unreachable

    NAVIGATION_DRIFT = "NAVIGATION_DRIFT"        # Subpath truncated, 404 route, or URL path mismatch in POM

    UNKNOWN = "UNKNOWN"                        # Available evidence cannot establish a root cause





class TriageAnalysisModel(BaseModel):

    """Detailed diagnosis emitted by Autonomous Root-Cause Triage."""

    module: str = Field(..., description="Target module route or name")

    module_slug: str = Field(..., description="Normalized slug for the module")

    test_title: str = Field(default="", description="Name or title of the failing test")

    root_cause: FailureRootCause = Field(..., description="Categorized root cause of failure")

    failing_locator: Optional[str] = Field(default=None, description="The locator expression that failed")

    repaired_locator: Optional[str] = Field(default=None, description="Suggested replacement locator expression")

    stack_trace_snippet: str = Field(default="", description="Extracted relevant lines from error trace")

    confidence_score: float = Field(default=0.0, description="Confidence score (0.0 - 1.0) of this diagnosis")

    healing_strategy: str = Field(default="MANUAL_REVIEW", description="Proposed healing action")

    diagnostic_evidence_path: Optional[str] = None

    failed_network_requests: List[Dict[str, Any]] = Field(default_factory=list, description="HTTP >= 400 network failures captured during execution")

    console_errors: List[str] = Field(default_factory=list, description="Uncaught console/page errors captured during execution")





class SelfHealingPRContract(RunOwnedModel):

    """

    Authoritative state machine contract for Autonomous Self-Healing and PR Generation (Phase 5).

    Persisted to qa-artifacts/triage/<module_slug>_pr_handoff.json.

    """

    pr_id: str = Field(..., description="Unique ID for this self-healing PR, e.g. pr_home_heal_001")

    module: str = Field(..., description="Target module route, e.g. '/' or '/dashboard.html'")

    module_slug: str = Field(..., description="Normalized slug for the module")

    target_files: List[str] = Field(default_factory=list, description="Files modified by the repair (POMs or specs)")

    root_cause: FailureRootCause = Field(..., description="Diagnosed root cause")

    triage_analysis: Optional[TriageAnalysisModel] = Field(default=None, description="Detailed RCA diagnostics")

    unified_diff: str = Field(default="", description="Git unified diff string representing the repair")

    patch_file_path: Optional[str] = Field(default=None, description="Path to generated .patch file")

    pr_summary_path: Optional[str] = Field(default=None, description="Path to generated PR_SUMMARY.md")

    model_config = ConfigDict(validate_assignment=True)

    verified: Literal[False] = Field(default=False, description="Qualified repair remains unproven; isolated PASS cannot set this flag")

    retest_passed: bool = Field(default=False, strict=True, description="Whether the isolated candidate retest passed")

    repair_qualification: Literal['UNQUALIFIED'] = 'UNQUALIFIED'

    verification_exit_code: int = Field(default=1, description="Exit code of verification re-test")

    verification_logs: str = Field(default="", description="Logs or stdout from verification re-test")

    repair_attempt_path: Optional[str] = Field(default=None, description="Owned immutable repair attempt evidence")

    status: LifecycleStatus = Field(default=LifecycleStatus.UNEXPLORED)

    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())



    _base_dir: Optional[Path] = PrivateAttr(default=None)



    def save(self, base_dir: Optional[Union[str, Path]] = None) -> Path:

        # model_copy(update=...) bypasses validation; validate before publication.

        type(self).model_validate(self.model_dump())

        self.bind_owner()

        target_dir = owned_state_path(base_dir or self._base_dir or "qa-artifacts/triage")

        self._base_dir = target_dir

        target_dir.mkdir(parents=True, exist_ok=True)

        target_path = owned_state_path(target_dir / f"{self.module_slug}_pr_handoff.json")

        self.updated_at = datetime.now(timezone.utc).isoformat()

        dump_data = self.model_dump() if hasattr(self, "model_dump") else self.dict()

        temp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")

        temp_path.write_text(json.dumps(dump_data, indent=2, default=str), encoding="utf-8")

        os.replace(temp_path, target_path)

        return target_path



    @classmethod

    def load(cls, slug_or_path: Union[str, Path], base_dir: Union[str, Path] = "qa-artifacts/triage") -> Optional["SelfHealingPRContract"]:

        p = Path(slug_or_path)

        base_dir = owned_state_path(base_dir)

        if not p.suffix:

            p = Path(base_dir) / f"{slug_or_path}_pr_handoff.json"

        p = owned_state_path(p)

        if not p.exists():

            return None

        try:

            data = json.loads(p.read_text(encoding="utf-8"))

            inst = cls(**data)

            inst.bind_owner()

            inst._base_dir = Path(base_dir) if base_dir else p.parent

            return inst

        except Exception:

            return None





class AuthHandshakeResult(BaseModel):

    """Result of the automated VIP Pass auth handshake engine."""

    success: bool = Field(..., description="Whether authentication state was successfully acquired and verified")

    method: str = Field(..., description="direct_api | stealth_browser | cached_valid | failed")

    session_path: str = Field(..., description="Path to storage_state JSON file")

    cookie_count: int = Field(default=0, description="Number of cookies saved in storage state")

    origin_count: int = Field(default=0, description="Number of origin localStorage entries saved")

    error: Optional[str] = Field(default=None, description="Detailed error message if authentication failed")

    authenticated_url: Optional[str] = Field(default=None, description="URL reached post-authentication")



# Re-export TestPlanIR

from schemas.test_plan_ir import (
    TestPlanIR,
    LocatorChainIR,
    PomMethodIR,
    SpecCallIR,
    AssertionIR,
    MatchMode,
    FrameSelectorIR,
    ContainerScopeIR,
    ActionStepIR,
    ActionKind,
    AssertionKind,
    ProvenanceTag,
    IRCompilationError,
    TraceStep,
    TraceTarget,
    CompactWorkflowTrace,
    is_volatile_assertion_text,
)



