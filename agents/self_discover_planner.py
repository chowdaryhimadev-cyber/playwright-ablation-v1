"""
agents/self_discover_planner.py
===============================
Implementation of Google DeepMind's Self-Discover framework for Autonomous QA.
(Zhou et al., 2024 - "Self-Discover: Large Language Models Self-Compose Reasoning Structures")

Before generating Playwright tests, the agent:
1. SELECTS atomic QA reasoning modules based on the PRD requirement and page DOM.
2. ADAPTS and composes them into an explicit structured reasoning structure.
3. Guides code generation to produce targeted, high-fidelity tests.
"""

from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
import json
import logging

logger = logging.getLogger("SelfDiscoverPlanner")

# The 15 Atomic QA Reasoning Modules
ATOMIC_QA_REASONING_MODULES: List[Dict[str, str]] = [
    {
        "id": "BOUNDARY_VALUE_ANALYSIS",
        "name": "Boundary Value Analysis",
        "description": "Test input fields at minimum, maximum, and out-of-bound character and numeric limits."
    },
    {
        "id": "NEGATIVE_INPUT_TESTING",
        "name": "Negative Input Testing",
        "description": "Submit empty, malformed, special-character, or invalid input patterns to verify validation feedback."
    },
    {
        "id": "STATE_TRANSITION_TESTING",
        "name": "State Transition Testing",
        "description": "Verify UI lifecycle state transitions before and after user interactions (e.g. Unauthenticated -> Authenticated)."
    },
    {
        "id": "RACE_CONDITION_CONCURRENCY",
        "name": "Race Condition / Concurrency Testing",
        "description": "Identify fast multi-click or rapid submission risks and ensure buttons debounce or disable upon click."
    },
    {
        "id": "ACCESSIBILITY_TREE_TRAVERSAL",
        "name": "Accessibility Tree Traversal",
        "description": "Locate interactive elements strictly using accessible semantic roles, aria-labels, and visible text."
    },
    {
        "id": "VISUAL_LAYOUT_VERIFICATION",
        "name": "Visual Layout Verification",
        "description": "Assert presence, visibility, and viewport positioning of critical hero and call-to-action components."
    },
    {
        "id": "NETWORK_REQUEST_INTERCEPTION",
        "name": "Network Request Interception",
        "description": "Verify network request dispatch, payload integrity, and graceful handling of 4xx/5xx responses."
    },
    {
        "id": "SESSION_COOKIE_PERSISTENCE",
        "name": "Session & Cookie Persistence",
        "description": "Verify state persistence across page refreshes and navigation via local storage and cookies."
    },
    {
        "id": "FORM_VALIDATION_FEEDBACK",
        "name": "Form Validation Feedback",
        "description": "Assert that invalid submissions show clear, accessible error messages and keep focus on the error field."
    },
    {
        "id": "NAVIGATION_FLOW_URL_CHECK",
        "name": "Navigation Flow & URL Assertion",
        "description": "Verify browser URL pattern changes, route redirection, and history back/forward integrity."
    },
    {
        "id": "ERROR_MESSAGE_ACCURACY",
        "name": "Error Message Accuracy",
        "description": "Ensure UI error text exactly matches the expected business rules defined in the PRD."
    },
    {
        "id": "DATA_GRID_MANIPULATION",
        "name": "Data Grid & Table Manipulation",
        "description": "Test sorting, filtering, pagination, and multi-row selection in data-heavy interfaces."
    },
    {
        "id": "PERFORMANCE_TIMING_THRESHOLD",
        "name": "Performance & Timing Threshold",
        "description": "Ensure navigation, async data hydration, and element visibility settle within explicit timeouts."
    },
    {
        "id": "SECURITY_HEADER_INPUT_SANITIZATION",
        "name": "Security & Input Sanitization",
        "description": "Test that script tags, SQL-like characters, or malicious inputs are escaped safely without XSS."
    },
    {
        "id": "VIEWPORT_RESPONSIVENESS",
        "name": "Viewport & Responsive Layout",
        "description": "Assert critical interactive components remain visible and clickable across standard desktop viewports."
    },
    {
        "id": "MATHEMATICAL_INVARIANT_CALCULATION",
        "name": "Mathematical & Arithmetic Invariants",
        "description": "Extract dynamic numeric DOM values (subtotal, tax %, discount, fee, shipping, grand total) and assert strict mathematical equality: Total = Subtotal + Tax - Discount."
    },
    {
        "id": "FINANCIAL_LEDGER_CONSISTENCY",
        "name": "Financial Ledger & Currency Consistency",
        "description": "Verify currency symbols ($/€/£/₹), debit/credit balance conservation, and detect illogical anomalies like $0 totals, negative balances, or duplicate fees."
    },
    {
        "id": "QUANTITY_CONSERVATION_AUDIT",
        "name": "Quantity & Item Count Conservation",
        "description": "Verify state conservation across dynamic actions: Adding N items increases cart badge/table count by exactly N; removing items decrements correctly."
    }
]


class ComposedQAPlan(BaseModel):
    module: str
    selected_module_ids: List[str]
    selected_module_names: List[str]
    reasoning_structure: str
    actionable_guidelines: List[str]


class SelfDiscoverPlanner:
    """
    Self-Discover planning agent that composes structured QA plans before test generation.
    """

    def __init__(self, available_modules: Optional[List[Dict[str, str]]] = None):
        self.atomic_modules = available_modules or ATOMIC_QA_REASONING_MODULES
        self.module_map = {m["id"]: m for m in self.atomic_modules}

    def select_modules_deterministic(self, module_name: str, requirement_text: str) -> List[str]:
        """
        Deterministic rule-based module selector based on keyword and semantic matching.
        Guarantees fast, robust, zero-token selection while supporting LLM enhancement.
        """
        selected: List[str] = ["ACCESSIBILITY_TREE_TRAVERSAL"]  # Always mandatory per AGENTS.md
        text_lower = f"{module_name} {requirement_text}".lower()

        if any(w in text_lower for w in ["login", "auth", "password", "username", "session", "signin"]):
            selected.extend(["SESSION_COOKIE_PERSISTENCE", "FORM_VALIDATION_FEEDBACK", "NAVIGATION_FLOW_URL_CHECK"])
        
        if any(w in text_lower for w in ["form", "input", "submit", "create", "edit", "enter", "type"]):
            if "FORM_VALIDATION_FEEDBACK" not in selected:
                selected.append("FORM_VALIDATION_FEEDBACK")
            selected.append("NEGATIVE_INPUT_TESTING")

        if any(w in text_lower for w in ["list", "grid", "table", "products", "customers", "search", "filter"]):
            selected.append("DATA_GRID_MANIPULATION")

        if any(w in text_lower for w in ["click", "button", "navigate", "redirect", "url", "route"]):
            if "NAVIGATION_FLOW_URL_CHECK" not in selected:
                selected.append("NAVIGATION_FLOW_URL_CHECK")

        if any(w in text_lower for w in ["speed", "load", "async", "render", "timeout"]):
            selected.append("PERFORMANCE_TIMING_THRESHOLD")

        if any(w in text_lower for w in ["tax", "price", "subtotal", "total", "discount", "fee", "cost", "math", "rate", "sum"]):
            selected.append("MATHEMATICAL_INVARIANT_CALCULATION")

        if any(w in text_lower for w in ["balance", "currency", "ledger", "credit", "debit", "wallet", "checkout", "billing"]):
            selected.append("FINANCIAL_LEDGER_CONSISTENCY")

        if any(w in text_lower for w in ["cart", "items", "quantity", "count", "badge", "add to cart", "remove"]):
            selected.append("QUANTITY_CONSERVATION_AUDIT")

        # Keep top 4 distinct modules
        unique_selected = []
        for s in selected:
            if s not in unique_selected:
                unique_selected.append(s)
        return unique_selected[:4]

    def select_modules_llm(self, module_name: str, requirement_text: str) -> Optional[List[str]]:
        """
        Stage 1 (SELECT): Uses LLM to select 2-4 most relevant atomic QA reasoning modules.
        Falls back to deterministic selection on any exception or timeout.
        """
        try:
            from utils.llm_client import call_llm
            modules_summary = "\n".join(f"- {m['id']}: {m['name']} — {m['description']}" for m in self.atomic_modules)
            prompt = f"""<system>
You are an expert QA Test Planner implementing Google DeepMind's Self-Discover framework.
Given a list of 18 Atomic QA Reasoning Modules, select the 2 to 4 modules most critical for testing the specified web feature.
Focus on business logic, mathematical invariants (taxes, prices, discounts), and accessible user flows.
</system>

<available_modules>
{modules_summary}
</available_modules>

<feature_to_test>
Module: {module_name}
Requirements: {requirement_text}
</feature_to_test>

Respond strictly with a JSON list of 2 to 4 module IDs, e.g. ["ACCESSIBILITY_TREE_TRAVERSAL", "MATHEMATICAL_INVARIANT_CALCULATION"].
"""
            raw_res = call_llm(prompt)
            clean = raw_res.strip().strip("`").replace("json", "").strip()
            parsed = json.loads(clean)
            if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
                valid_ids = [mid for mid in parsed if mid in self.module_map]
                if "ACCESSIBILITY_TREE_TRAVERSAL" not in valid_ids:
                    valid_ids.insert(0, "ACCESSIBILITY_TREE_TRAVERSAL")
                return valid_ids[:4]
        except Exception as e:
            logger.warning(f"LLM module selection failed: {e}; falling back to deterministic selector")
        return None

    def compose_plan(self, module_name: str, requirement_text: str, use_llm: bool = True) -> ComposedQAPlan:
        """
        Stage 2 (COMPOSE): Composes actionable instructions based on selected modules.
        """
        selected_ids = None
        if use_llm:
            selected_ids = self.select_modules_llm(module_name, requirement_text)

        if not selected_ids:
            selected_ids = self.select_modules_deterministic(module_name, requirement_text)

        selected_names = [self.module_map[mid]["name"] for mid in selected_ids if mid in self.module_map]

        guidelines = []
        for mid in selected_ids:
            if mid == "ACCESSIBILITY_TREE_TRAVERSAL":
                guidelines.append("Strictly target elements using getByRole, getByLabel, or getByText from the live AX Tree.")
            elif mid == "SESSION_COOKIE_PERSISTENCE":
                guidelines.append("Ensure tests respect authentication state and do not fail on legitimate session redirects.")
            elif mid == "FORM_VALIDATION_FEEDBACK":
                guidelines.append("Assert that submitting empty or invalid data displays visible validation messages.")
            elif mid == "NEGATIVE_INPUT_TESTING":
                guidelines.append("Include tests for invalid format inputs and verify submission is prevented.")
            elif mid == "NAVIGATION_FLOW_URL_CHECK":
                guidelines.append("Assert URL transitions using expect(page).toHaveURL() with flexible regex patterns.")
            elif mid == "DATA_GRID_MANIPULATION":
                guidelines.append("Verify data table loading, search input responsiveness, and row count visibility.")
            elif mid == "PERFORMANCE_TIMING_THRESHOLD":
                guidelines.append("Use proper waitForLoadState or locator assertions instead of arbitrary timeouts.")
            elif mid == "BOUNDARY_VALUE_ANALYSIS":
                guidelines.append("Test text inputs with maximum length boundary values and assert truncation or validation.")
            elif mid == "RACE_CONDITION_CONCURRENCY":
                guidelines.append("Verify submit buttons disable or debounce immediately upon first click.")
            elif mid == "VISUAL_LAYOUT_VERIFICATION":
                guidelines.append("Assert primary call-to-action buttons and headings are visible in viewport.")
            elif mid == "NETWORK_REQUEST_INTERCEPTION":
                guidelines.append("Assert network request response status is 200/201 and mock error states.")
            elif mid == "ERROR_MESSAGE_ACCURACY":
                guidelines.append("Assert exact error message strings or accessible alert elements appear on failure.")
            elif mid == "SECURITY_HEADER_INPUT_SANITIZATION":
                guidelines.append("Assert malicious script tags and HTML entities are rendered as plain text.")
            elif mid == "VIEWPORT_RESPONSIVENESS":
                guidelines.append("Verify key components remain visible without horizontal scrollbar overflow.")
            elif mid == "MATHEMATICAL_INVARIANT_CALCULATION":
                guidelines.append("Extract dynamic numeric values from the DOM (subtotal, tax, discounts) using CognitiveAssertions.parseCurrency and assert mathematical equality with CognitiveAssertions.assertMath.")
            elif mid == "FINANCIAL_LEDGER_CONSISTENCY":
                guidelines.append("Verify currency formatting and assert non-zero/non-negative total values on checkout or billing views.")
            elif mid == "QUANTITY_CONSERVATION_AUDIT":
                guidelines.append("Assert item count conservation: adding N items increments the cart badge or table rows by exactly N.")

        structure = (
            f"Testing Plan for Module '{module_name}':\n"
            f"Core Reasoning Focus: {', '.join(selected_names)}.\n"
            f"Strategy: Evaluate requirement against live DOM using accessibility tree semantics, "
            f"assert state and URL transitions deterministically, and test negative/validation paths."
        )

        plan = ComposedQAPlan(
            module=module_name,
            selected_module_ids=selected_ids,
            selected_module_names=selected_names,
            reasoning_structure=structure,
            actionable_guidelines=guidelines,
        )
        logger.info(f"Self-Discover plan composed for {module_name} with modules: {selected_ids}")
        return plan
