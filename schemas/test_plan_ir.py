"""Typed Intermediate Representation (IR) for deterministic Playwright code generation."""
from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal, Optional, Union
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


INTERACTIVE_ROLES_REQUIRING_NAME = frozenset({
    "link",
    "button",
    "textbox",
    "searchbox",
    "combobox",
    "tab",
    "menuitem",
    "checkbox",
    "radio",
    "switch",
    "option",
})

COLLECTION_CONTAINER_ROLES = frozenset({"list", "table", "grid", "tree"})

VALID_LANDMARK_ROLES = frozenset({
    "navigation",
    "main",
    "search",
    "region",
    "dialog",
    "alertdialog",
    "grid",
    "banner",
    "contentinfo",
    "complementary",
    "form",
    "table",
    "tablist",
    "article",
    "row",
    "listitem",
    "group",
    "menu",
    "menubar",
})

SAFE_UNNAMED_LANDMARK_ROLES = frozenset({
    "main",
    "search",
    "banner",
    "menu",
    "menubar",
    "dialog",
})


class MatchMode(str, Enum):
    EXACT = "exact"                              # getByRole(role, { name: '...', exact: true })
    ANCHORED_BADGE_REGEX = "anchored_badge_regex"  # getByRole(role, { name: /^Label(?:\s*\(\d[\d,.kKmM]*\))?$/i })
    REGEX = "regex"                              # getByRole(role, { name: /pattern/flags })
    TEXT_EXACT = "text_exact"                    # getByText('...', { exact: true })
    TEXT_SUBSTRING = "text_substring"            # getByText('...', { exact: false })
    PLACEHOLDER_EXACT = "placeholder_exact"      # getByPlaceholder('...', { exact: true })
    LABEL_EXACT = "label_exact"                  # getByLabel('...', { exact: true })
    TITLE_EXACT = "title_exact"                  # getByTitle('...', { exact: true })
    TEST_ID = "test_id"                          # getByTestId('...')
    FORM_ATTR = "form_attr"                      # locator('[name="..."]') / locator('#id') for live-verified unlabeled inputs
    NONE = "none"                                # getByRole(role) — ONLY valid inside a ContainerScopeIR, frameLocator, or live_captured unlabeled control


class FrameSelectorIR(BaseModel):
    """Single iframe hop in an outer-to-inner frameLocator chain."""
    title: Optional[str] = None
    name: Optional[str] = None
    url_substring: Optional[str] = None
    selector: Optional[str] = None
    nth_index: Optional[int] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_frame_identifier(self) -> FrameSelectorIR:
        if not (self.title or self.name or self.url_substring or self.selector):
            raise ValueError("FrameSelectorIR requires at least one of selector, title, name, or url_substring")
        return self


class ContainerScopeIR(BaseModel):
    """Semantic ancestor scope (landmark, dialog, table row, or listitem)."""
    role: str
    match_mode: MatchMode = MatchMode.EXACT
    name: Optional[str] = None
    regex_pattern: Optional[str] = None
    regex_flags: str = "i"
    has_text: Optional[str] = None
    has_text_exact: bool = False
    nth_index: Optional[int] = Field(default=None, ge=0)
    test_id: Optional[str] = None
    test_id_attr: Optional[str] = None

    @field_validator("role")
    @classmethod
    def validate_container_role(cls, v: str) -> str:
        role = v.strip()
        if role not in VALID_LANDMARK_ROLES and role != "generic":
            raise ValueError(f"Unsupported container role {role!r}; must be in {sorted(VALID_LANDMARK_ROLES)}")
        return role

    @model_validator(mode="after")
    def validate_scope_predicate(self) -> ContainerScopeIR:
        if self.test_id and self.test_id.strip():
            return self
        if self.match_mode == MatchMode.EXACT and not self.name and not self.has_text and self.role not in SAFE_UNNAMED_LANDMARK_ROLES:
            raise ValueError(
                f"Container role {self.role!r} requires name or has_text unless role in {sorted(SAFE_UNNAMED_LANDMARK_ROLES)}"
            )
        if self.match_mode == MatchMode.NONE and not self.name and not self.has_text and self.role == "form":
            raise ValueError(
                "Unnamed ContainerScopeIR for role 'form' is forbidden (Chromium HTML-AAM does not expose unnamed <form>)"
            )
        if self.match_mode == MatchMode.REGEX and not self.regex_pattern:
            raise ValueError("ContainerScopeIR with match_mode='regex' requires regex_pattern")
        return self


class LocatorChainIR(BaseModel):
    """Complete, trace-grounded Playwright locator AST specification."""
    property_name: str = Field(..., pattern=r"^[a-z][a-zA-Z0-9]*$")
    frames: list[FrameSelectorIR] = Field(default_factory=list)
    container: Optional[ContainerScopeIR] = None
    role: Optional[str] = None
    observed_role: Optional[str] = None
    match_mode: MatchMode = MatchMode.EXACT
    value: Optional[str] = None
    exact: Optional[bool] = None
    regex_flags: str = "i"
    has_text: Optional[str] = None
    nth_index: Optional[int] = Field(default=None, ge=0)
    test_id_attr: Optional[str] = None
    visible_only: bool = False
    is_collection_container: bool = False
    is_zero_box_wrapper: bool = False
    collection_item_role: Optional[Literal["listitem", "row", "treeitem", "gridcell"]] = None
    locator_source: Literal["live_captured", "offline_fallback"] = "offline_fallback"

    @property
    def semantic_role(self) -> Optional[str]:
        """Return observed ARIA role even when locator syntax uses getByLabel/getByPlaceholder/getByTestId."""
        val = (self.observed_role or self.role or "").strip().lower()
        return val or None

    @model_validator(mode="after")
    def enforce_locator_invariants(self) -> LocatorChainIR:
        if self.match_mode == MatchMode.NONE:
            if not self.role:
                raise ValueError("match_mode='none' requires an explicit ARIA role")
            if self.container is None and not self.frames and not (self.has_text and self.has_text.strip()) and self.locator_source != "live_captured":
                raise ValueError(
                    f"Naked getByRole({self.role!r}) forbidden without a ContainerScopeIR (AST Rule 13)"
                )
        elif self.match_mode in (
            MatchMode.EXACT,
            MatchMode.ANCHORED_BADGE_REGEX,
            MatchMode.REGEX,
            MatchMode.TEXT_EXACT,
            MatchMode.TEXT_SUBSTRING,
            MatchMode.PLACEHOLDER_EXACT,
            MatchMode.LABEL_EXACT,
            MatchMode.TITLE_EXACT,
            MatchMode.TEST_ID,
            MatchMode.FORM_ATTR,
        ):
            if not self.value or not self.value.strip():
                raise ValueError(f"match_mode={self.match_mode.value!r} requires a non-empty value")

        if self.role in COLLECTION_CONTAINER_ROLES:
            self.is_collection_container = True
            if not self.collection_item_role:
                self.collection_item_role = "row" if self.role in ("table", "grid") else "listitem"

        return self


TRACE_METADATA_KEYS: frozenset[str] = frozenset({
    "rendered_control_delta",
    "rendered_text_delta",
    "semantic_delta",
    "settled_rendered_control_delta",
    "settled_semantic_delta",
    "settled_rendered_text_delta",
    "final_observed_text_lines",
    "value_source",
    "observed_primary_headings",
    "observed_at",
    "before_rendered",
    "after_rendered",
    "before_url",
    "after_url",
    "timestamp",
    "before_snapshot",
    "after_snapshot",
    "snapshot",
    "sequence",
    "step_index",
    "reason",
    "intent_quote",
    "status",
    "observation_mode",
    "outcome_ids",
    "_evidence_context",
    "persistence_baseline",
    "dialog_events",
    "before_input_values",
    "after_input_values",
    "before_control_states",
    "after_control_states",
    "observed_wait_ms",
    "transient_mutations",
    "network_fatal_errors",
    "network_warnings",
    "same_origin_mutations",
    "portal_containers",
})

KNOWN_ACTION_FLAGS: frozenset[str] = frozenset({
    "action", "target", "target_id", "role", "name", "selector", "url",
    "value", "text", "submit", "slowly", "key", "key_name", "key_code", "option_value",
    "option_id", "files", "paths", "dialog_action", "prompt_text", "handle_dialog",
    "destination", "destination_target", "to_target", "source", "target_destination",
    "contenteditable", "is_contenteditable",
    "frames", "frame_chain", "frame_path", "frame_index", "iframe_id", "playwright_locator",
    "captured_locator", "captured_locator_count", "captured_locator_verified",
    "exact_match", "landmark", "snapshot_role_records", "context_index", "observed_index",
    "id", "input_id", "credential_env", "text_source", "shadow_id", "cursor_id",
    "parent_role", "frame_url", "coordinates", "button", "modifiers", "transient_events",
})


class TraceTarget(BaseModel):
    """Typed target payload shared across Explorer, Trace Synthesis, and IR Compiler."""

    model_config = ConfigDict(extra="allow")

    role: Optional[str] = None
    name: Optional[str] = None
    ref: Optional[str] = None
    url: Optional[str] = None
    playwright_locator: Optional[str] = None
    captured_locator: Optional[str] = None
    captured_locator_count: Optional[Union[int, str]] = None
    captured_locator_verified: Optional[Union[bool, str]] = None
    observed_count: Optional[Union[int, str]] = None
    observed_index: Optional[Union[int, str]] = None
    container: Optional[dict[str, Any]] = None
    landmark: Optional[dict[str, Any]] = None
    parent: Optional[dict[str, Any]] = None
    snapshot_role_records: Optional[list[Any]] = None
    container_anchor_text: Optional[str] = None
    interactive_text: Optional[Union[bool, str]] = None
    dom_text: Optional[str] = None


class TraceStep(BaseModel):
    """Single shared compact trace step contract across Explorer, Trace Synthesis, and IR Compiler."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    # Canonical ordering & core action identity
    step_index: Optional[int] = None
    sequence: Optional[int] = None
    action: Union[str, dict[str, Any]] = "click"
    target: Optional[Union[TraceTarget, dict[str, Any]]] = None

    # Navigation & snapshot metadata
    before_url: Optional[str] = None
    after_url: Optional[str] = None
    before_snapshot: Optional[str] = None
    after_snapshot: Optional[str] = None
    snapshot: Optional[str] = None
    before_rendered: Optional[Union[str, dict[str, Any]]] = None
    after_rendered: Optional[Union[str, dict[str, Any]]] = None

    # Telemetry & state diffs
    dialog_events: list[dict[str, Any]] = Field(default_factory=list)
    before_input_values: dict[str, Any] = Field(default_factory=dict)
    after_input_values: dict[str, Any] = Field(default_factory=dict)
    before_control_states: list[dict[str, Any]] = Field(default_factory=list)
    after_control_states: list[dict[str, Any]] = Field(default_factory=list)
    observed_wait_ms: Optional[int] = None
    transient_mutations: list[dict[str, Any]] = Field(default_factory=list)
    network_fatal_errors: list[dict[str, Any]] = Field(default_factory=list)
    network_warnings: list[dict[str, Any]] = Field(default_factory=list)
    same_origin_mutations: list[dict[str, Any]] = Field(default_factory=list)
    portal_containers: list[dict[str, Any]] = Field(default_factory=list)
    persistence_baseline: list[dict[str, Any]] = Field(default_factory=list)
    observed_primary_headings: list[Any] = Field(default_factory=list)
    semantic_delta: Optional[Union[dict[str, Any], list[Any]]] = None
    rendered_control_delta: Optional[Union[dict[str, Any], list[Any]]] = None
    rendered_text_delta: Optional[Union[dict[str, Any], list[Any]]] = None
    settled_rendered_control_delta: Optional[Union[dict[str, Any], list[Any]]] = None
    settled_semantic_delta: Optional[Union[dict[str, Any], list[Any]]] = None
    settled_rendered_text_delta: Optional[Union[dict[str, Any], list[Any]]] = None
    final_observed_text_lines: list[str] = Field(default_factory=list)

    # Trace metadata
    value_source: Optional[str] = None
    observed_at: Optional[str] = None
    timestamp: Optional[Union[str, float, int]] = None
    reason: Optional[str] = None
    intent_quote: Optional[str] = None
    status: Optional[str] = None
    observation_mode: Optional[str] = None
    outcome_ids: list[str] = Field(default_factory=list)
    evidence_context: Optional[dict[str, Any]] = Field(default=None, alias="_evidence_context")

    # Action flags (shared with KNOWN_ACTION_FLAGS)
    target_id: Optional[Union[int, str]] = None
    role: Optional[str] = None
    name: Optional[str] = None
    selector: Optional[str] = None
    url: Optional[str] = None
    value: Optional[Any] = None
    text: Optional[str] = None
    submit: Optional[bool] = None
    slowly: Optional[bool] = None
    key: Optional[str] = None
    key_name: Optional[str] = None
    key_code: Optional[str] = None
    option_value: Optional[str] = None
    option_id: Optional[Union[int, str]] = None
    files: Optional[Union[list[str], str]] = None
    paths: Optional[Union[list[str], str]] = None
    dialog_action: Optional[str] = None
    prompt_text: Optional[str] = None
    handle_dialog: Optional[Any] = None
    destination: Optional[dict[str, Any]] = None
    destination_target: Optional[dict[str, Any]] = None
    to_target: Optional[dict[str, Any]] = None
    source: Optional[Any] = None
    target_destination: Optional[dict[str, Any]] = None
    contenteditable: Optional[bool] = None
    is_contenteditable: Optional[bool] = None
    frames: Optional[list[Any]] = None
    frame_chain: Optional[list[Any]] = None
    frame_path: Optional[Any] = None
    frame_index: Optional[Union[int, str]] = None
    iframe_id: Optional[str] = None
    playwright_locator: Optional[str] = None
    captured_locator: Optional[str] = None
    captured_locator_count: Optional[Union[int, str]] = None
    captured_locator_verified: Optional[Union[bool, str]] = None
    exact_match: Optional[bool] = None
    landmark: Optional[dict[str, Any]] = None
    snapshot_role_records: Optional[list[Any]] = None
    context_index: Optional[Union[int, str]] = None
    observed_index: Optional[Union[int, str]] = None
    id: Optional[Union[int, str]] = None
    input_id: Optional[Union[int, str]] = None
    credential_env: Optional[str] = None
    text_source: Optional[str] = None
    shadow_id: Optional[str] = None
    cursor_id: Optional[str] = None
    parent_role: Optional[str] = None
    frame_url: Optional[str] = None
    coordinates: Optional[Any] = None
    button: Optional[str] = None
    modifiers: Optional[list[str]] = None
    transient_events: Optional[list[Any]] = None
    verified_locator: Optional[dict[str, Any]] = None
    verified_assertion_anchors: Optional[list[dict[str, Any]]] = None


class CompactWorkflowTrace(BaseModel):
    """Top-level compacted workflow trace consumed by utils/ir_compiler.py."""

    model_config = ConfigDict(extra="allow")

    status: str = "observed"
    actions: list[TraceStep] = Field(default_factory=list)
    evidence_scope: Optional[str] = None
    gap: Optional[str] = None
    storage_state_path: Optional[str] = None
    auth_state: Optional[Any] = None
    extra_http_headers: dict[str, str] = Field(default_factory=dict)


ALLOWED_TRACE_KEYS: frozenset[str] = frozenset(TraceStep.model_fields.keys()) | KNOWN_ACTION_FLAGS | TRACE_METADATA_KEYS


_VOLATILE_TIME_RE = re.compile(
    r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:\s*[AP]M)?\b",
    re.IGNORECASE,
)
_VOLATILE_ISO_DATE_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?)?\b",
    re.IGNORECASE,
)
_VOLATILE_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_VOLATILE_NAMED_TOKEN_RE = re.compile(
    r"\b(?:session|req|request|trace|corr(?:elation)?|csrf|token)"
    r"(?:[\s_-]*id\b)?"
    r"(?:\s*[:=#]\s*[A-Za-z0-9_-]{8,}|(?:\s+|[_-])(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{8,})\b",
    re.IGNORECASE,
)
_VOLATILE_HEX_ID_RE = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{16,}\b", re.IGNORECASE)
_VOLATILE_BASE64_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_+/])"
    r"(?=[A-Za-z0-9_+/]*[A-Za-z])"
    r"(?:"
    r"(?=[A-Za-z0-9_+/]*\d)(?=[A-Za-z0-9_+/]*[+/])[A-Za-z0-9_+/]{16,}={0,2}"
    r"|(?=[A-Za-z0-9_+/=]{16,})[A-Za-z0-9_+/]{14,}={1,2}"
    r")"
    r"(?![A-Za-z0-9_+/=])"
)
_VOLATILE_OPAQUE_TOKEN_RE = re.compile(
    r"\b(?=[A-Za-z0-9_]*\d)(?=[A-Za-z0-9_]*[A-Za-z])"
    r"(?=(?:[A-Za-z_]*\d){4,}|[A-Za-z_]*\d[0-9_]*[A-Za-z])"
    r"[A-Za-z0-9_]{16,}\b"
)
_VOLATILE_LONG_DIGITS_RE = re.compile(r"\b\d{16,}\b")


def is_volatile_assertion_text(text: str) -> bool:
    """Return True if text matches volatile DOM patterns (timestamps, ISO dates, UUIDs, session/request IDs).

    Preserves stable business identifiers (e.g. 'SKU-900', 'TKT-201', 'INV-102', '0 selected')
    and normal multi-word labels (e.g. 'Team Flight', 'Thermal Scanner').
    """
    if not text or not isinstance(text, str):
        return False
    candidate = text.strip()
    if not candidate:
        return False
    return bool(
        _VOLATILE_ISO_DATE_RE.search(candidate)
        or _VOLATILE_TIME_RE.search(candidate)
        or _VOLATILE_UUID_RE.search(candidate)
        or _VOLATILE_NAMED_TOKEN_RE.search(candidate)
        or _VOLATILE_HEX_ID_RE.search(candidate)
        or _VOLATILE_BASE64_TOKEN_RE.search(candidate)
        or _VOLATILE_OPAQUE_TOKEN_RE.search(candidate)
        or _VOLATILE_LONG_DIGITS_RE.search(candidate)
    )


class IRCompilationError(Exception):
    """Raised when FlowExplorer trace actions or flags cannot be mapped deterministically to IR."""
    pass


class ActionKind(str, Enum):
    CLICK = "click"
    DBLCLICK = "dblclick"
    HOVER = "hover"
    FILL = "fill"
    PRESS_SEQUENTIALLY = "press_sequentially"
    PRESS = "press"
    CHECK = "check"
    UNCHECK = "uncheck"
    SELECT_OPTION = "select_option"
    SET_INPUT_FILES = "set_input_files"
    HANDLE_DIALOG = "handle_dialog"
    DRAG_TO = "drag_to"
    NAVIGATE_TO_DEST = "navigate_to_dest"
    RELOAD = "reload"
    GO_BACK = "go_back"
    GO_FORWARD = "go_forward"
    KEYBOARD_PRESS = "keyboard_press"
    WAIT = "wait"


class ActionRole(str, Enum):
    BUSINESS_MUTATION = "business_mutation"
    NAVIGATION = "navigation"
    LOGIN_SETUP = "login_setup"
    SCAFFOLDING = "scaffolding"


class ValueSourceKind(str, Enum):
    LITERAL = "literal"
    UNIQUE_VALUE = "unique_value"
    EXTERNAL_FIXTURE = "external_fixture"
    SECRET_ENV = "secret_env"
    SEARCH_QUERY = "search_query"


class UniqueValueShape(str, Enum):
    USERNAME = "username"
    EMAIL = "email"
    SLUG = "slug"
    TEXT = "text"


class RuntimeVarIR(BaseModel):
    """Spec-level runtime variable declaration (unique_value or external_fixture)."""
    var_name: str = Field(..., pattern=r"^[a-z][a-zA-Z0-9]*$")
    source: Literal["unique_value", "external_fixture"]
    unique_shape: Optional[UniqueValueShape] = None
    prefix: str = "qa"
    env_var: Optional[str] = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    required: bool = True
    fallback_value: Optional[str] = None

    @model_validator(mode="after")
    def _validate_runtime_var(self) -> RuntimeVarIR:
        if self.source == "unique_value" and self.unique_shape is None:
            self.unique_shape = UniqueValueShape.USERNAME
        if self.source == "external_fixture" and not self.env_var:
            raise ValueError("external_fixture RuntimeVarIR requires env_var")
        return self


class ActionStepIR(BaseModel):
    """Single deterministic user action inside a POM method."""
    kind: ActionKind
    target_property: str
    step_index: Optional[int] = None
    destination_property: Optional[str] = None
    input_param_name: Optional[str] = None
    default_test_value: Optional[str] = None
    key_name: Optional[str] = None
    files: list[str] = Field(default_factory=list)
    dialog_action: Optional[Literal["accept", "dismiss"]] = None
    dialog_prompt_text: Optional[str] = None
    requires_frame_hydration_guard: bool = False
    action_role: ActionRole = ActionRole.BUSINESS_MUTATION
    value_source: ValueSourceKind = ValueSourceKind.LITERAL
    secret_env_var: Optional[str] = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    target_region: Optional[str] = None
    ablated: bool = False
    is_verified_noop: bool = False
    route_url: Optional[str] = None

    @model_validator(mode="after")
    def _default_dialog_scaffolding_role(self) -> ActionStepIR:
        if self.kind == ActionKind.HANDLE_DIALOG and "action_role" not in self.model_fields_set:
            self.action_role = ActionRole.SCAFFOLDING
        return self


class PomMethodIR(BaseModel):
    """Typed Page Object Model method synthesized from grouped trace steps."""
    method_name: str = Field(..., pattern=r"^[a-z][a-zA-Z0-9]*$")
    params: list[str] = Field(default_factory=list)
    steps: list[ActionStepIR] = Field(default_factory=list)


class AssertionKind(str, Enum):
    TO_BE_VISIBLE = "to_be_visible"
    NOT_TO_BE_VISIBLE = "not_to_be_visible"
    TO_BE_HIDDEN = "to_be_hidden"
    TO_BE_CHECKED = "to_be_checked"
    TO_HAVE_URL = "to_have_url"
    TO_HAVE_TEXT = "to_have_text"
    NOT_TO_HAVE_TEXT = "not_to_have_text"
    TO_CONTAIN_TEXT = "to_contain_text"
    NOT_TO_CONTAIN_TEXT = "not_to_contain_text"
    TO_HAVE_ATTRIBUTE = "to_have_attribute"
    TO_HAVE_VALUE = "to_have_value"
    TO_HAVE_COUNT_MIN = "to_have_count_min"
    TO_HAVE_COUNT_MAX = "to_have_count_max"
    TO_CONTAIN_DIALOG_MESSAGE = "to_contain_dialog_message"


class ProvenanceTag(str, Enum):
    EXPLICIT_INTENT = "EXPLICIT_INTENT"
    OBSERVED_OUTCOME = "OBSERVED_OUTCOME"
    STATE_TRANSITION = "STATE_TRANSITION"


class CheckpointCategory(str, Enum):
    ACTION_ECHO = "ACTION_ECHO"
    STATE_TRANSITION = "STATE_TRANSITION"
    WORKFLOW_OUTCOME = "WORKFLOW_OUTCOME"
    BUSINESS_INVARIANT = "BUSINESS_INVARIANT"


class AssertionCheckpoint(BaseModel):
    """Structured workflow-level assertion checkpoint linked to an executed workflow step."""
    step_id: str
    requirement_id: str
    expected_state: str
    target_node_or_container: str
    assertion_type: AssertionKind
    expected_value: Optional[str] = None
    category: CheckpointCategory
    evidence: str = ""
    region_scope: Optional[Literal["same_region", "other_region", "modal", "page"]] = None
    source_region: Optional[str] = None


AcceptanceCriterionKind = Literal[
    "route_reached",
    "state_changed",
    "entity_persisted",
    "validation_error",
    "content_visible",
    "dialog_handled",
]


class AcceptanceCriterion(BaseModel):
    """Atomic, typed acceptance criterion decomposed from a plain-English user goal."""
    id: str
    kind: AcceptanceCriterionKind
    description: str
    expected_signals: list[str] = Field(default_factory=list)
    required: bool = True


class ObservedNodeKind(str, Enum):
    TEXT = "text"
    CONTROL = "control"
    ARIA_ROLE = "aria_role"
    REGION = "region"


class ObservedNode(BaseModel):
    """Ground-truth DOM/AX node captured by FlowExplorer (never fabricated from prompt text)."""
    node_id: str  # e.g. "D1", "D2", "N1"
    ref: Optional[str] = None  # Live MCP/ariaSnapshot ref, e.g. "e84"
    kind: ObservedNodeKind = ObservedNodeKind.CONTROL
    role: Optional[str] = None
    name: Optional[str] = None
    exact_text: Optional[str] = None  # Exact rendered text, e.g. "Page 2 of 4"
    landmark_role: Optional[str] = None  # e.g. "main", "dialog"
    landmark_name: Optional[str] = None
    aria_snapshot_yaml: Optional[str] = None
    in_causal_delta: bool = False
    attributes: dict[str, str] = Field(default_factory=dict)


class AssertionIR(BaseModel):
    """Verifiable post-action assertion tied to a DISCOVERY obligation."""
    obligation_id: str = Field(..., pattern=r"^O\d+$")
    provenance: ProvenanceTag
    description: str
    kind: AssertionKind
    negated: bool = False
    target_property: Optional[str] = None
    expected_value: Optional[str] = None
    expected_var_name: Optional[str] = None
    expected_prefix: Optional[str] = None
    expected_suffix: Optional[str] = None
    expected_regex_pattern: Optional[str] = None
    expected_regex_flags: str = "i"
    min_count: Optional[int] = Field(default=None, ge=1)
    max_count: Optional[int] = Field(default=None, ge=0)
    attribute_name: Optional[str] = None
    assert_on_first_collection_item: bool = False
    observed_node_id: Optional[str] = None
    unobservable_reason: Optional[str] = None
    checkpoint: Optional[AssertionCheckpoint] = None
    timeout_ms: Optional[int] = None
    region_scope: Optional[Literal["same_region", "other_region", "modal", "page"]] = None
    source_region: Optional[str] = None


class SpecCallIR(BaseModel):
    """Ordered test execution step in *.spec.ts."""
    step_type: Literal["goto", "pom_call", "assertion"]
    url_path: Optional[str] = None
    pom_method: Optional[str] = None
    pom_args: list[str] = Field(default_factory=list)
    pom_var_args: list[Optional[str]] = Field(default_factory=list)
    assertion: Optional[AssertionIR] = None


class TestPlanIR(BaseModel):
    """Top-level IR consumed by validators/ts_emitter.ts."""
    __test__ = False
    module_name: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    pom_class_name: str = Field(..., pattern=r"^[A-Z][a-zA-Z0-9]*Page$")
    pom_instance_name: str = Field(..., pattern=r"^[a-z][a-zA-Z0-9]*Page$")
    test_title: str
    base_url_fallback: str = "/"
    storage_state_path: Optional[str] = None
    extra_http_headers: dict[str, str] = Field(default_factory=dict)
    run_id_env: str = "ABLATION_RUN_ID"
    setup_boundary_steps: int = 0
    runtime_vars: list[RuntimeVarIR] = Field(default_factory=list)
    locators: list[LocatorChainIR]
    methods: list[PomMethodIR]
    spec_flow: list[SpecCallIR]
    observed_nodes: dict[str, ObservedNode] = Field(default_factory=dict)
    checkpoints: list[AssertionCheckpoint] = Field(default_factory=list)

    @model_validator(mode="after")
    def cross_validate_ir(self) -> TestPlanIR:
        locator_map = {loc.property_name: loc for loc in self.locators}
        if len(locator_map) != len(self.locators):
            raise ValueError("Duplicate property_name entries in TestPlanIR.locators")

        method_map = {m.method_name: m for m in self.methods}
        if len(method_map) != len(self.methods):
            raise ValueError("Duplicate method_name entries in TestPlanIR.methods")

        for method in self.methods:
            for step in method.steps:
                if step.kind in (
                    ActionKind.HANDLE_DIALOG,
                    ActionKind.NAVIGATE_TO_DEST,
                    ActionKind.RELOAD,
                    ActionKind.GO_BACK,
                    ActionKind.GO_FORWARD,
                    ActionKind.KEYBOARD_PRESS,
                    ActionKind.WAIT,
                ):
                    continue
                loc = locator_map.get(step.target_property)
                if not loc:
                    raise ValueError(f"Method {method.method_name!r} references unknown locator {step.target_property!r}")
                if loc.frames:
                    step.requires_frame_hydration_guard = True
                if step.kind == ActionKind.DRAG_TO:
                    if not step.destination_property or step.destination_property not in locator_map:
                        raise ValueError(
                            f"Method {method.method_name!r} DRAG_TO references unknown destination locator {step.destination_property!r}"
                        )
                    if locator_map[step.destination_property].frames:
                        step.requires_frame_hydration_guard = True

        var_names = {rv.var_name for rv in self.runtime_vars}
        if len(var_names) != len(self.runtime_vars):
            raise ValueError("Duplicate var_name entries in TestPlanIR.runtime_vars")

        has_assertion = False
        for call in self.spec_flow:
            if call.step_type == "pom_call":
                if not call.pom_method or call.pom_method not in method_map:
                    raise ValueError(f"Spec calls undefined POM method {call.pom_method!r}")
                for vn in call.pom_var_args:
                    if vn is not None and vn not in var_names:
                        raise ValueError(f"Spec call references undeclared runtime var {vn!r}")
            elif call.step_type == "assertion":
                has_assertion = True
                if not call.assertion:
                    raise ValueError("step_type='assertion' requires an AssertionIR payload")
                a = call.assertion
                if a.expected_var_name and a.expected_var_name not in var_names:
                    raise ValueError(f"Assertion {a.obligation_id} references undeclared runtime var {a.expected_var_name!r}")
                if a.kind not in (AssertionKind.TO_HAVE_URL, AssertionKind.TO_CONTAIN_DIALOG_MESSAGE):
                    if not a.target_property or a.target_property not in locator_map:
                        raise ValueError(f"Assertion {a.obligation_id} references unknown locator {a.target_property!r}")
                    if self.observed_nodes and a.observed_node_id:
                        if a.observed_node_id not in self.observed_nodes and a.observed_node_id != "UNOBSERVABLE":
                            raise ValueError(
                                f"IR_UNGROUNDED_REF: Assertion {a.obligation_id} references unobserved node {a.observed_node_id!r}"
                            )
                    target_loc = locator_map[a.target_property]
                    # Rule 16b encoded structurally: never assert .toBeVisible() on a 0x0 collection wrapper
                    if a.kind == AssertionKind.TO_BE_VISIBLE and not a.negated and (
                        target_loc.is_zero_box_wrapper or target_loc.is_collection_container
                    ):
                        a.assert_on_first_collection_item = True

        if not has_assertion:
            raise ValueError("TestPlanIR.spec_flow must contain at least one AssertionIR")

        return self
