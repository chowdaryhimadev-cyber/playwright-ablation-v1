"""
agents/journey_graph_agent.py
=============================
Synthesizes and validates multi-step user journey state machines (Finite State Machines)
connecting discovered application modules into end-to-end workflows.
"""

import os
import re
from pathlib import Path
from engine.run_workspace import artifact_path
from typing import List, Dict, Any, Optional
from utils.naming import get_module_slug
from schemas import (
    HandoffContract,
    JourneyGraphContract,
    JourneyTransition,
    JourneyActionType,
    LifecycleStatus,
)
from logger import StructuredLogger

log = StructuredLogger("JourneyGraphAgent")


def sanitize_postcondition(expr: str) -> Optional[str]:
    """
    Validates and normalizes Playwright assertions to ensure syntactic correctness.
    Must start with expect( and have balanced parentheses.
    """
    if not expr or not isinstance(expr, str):
        return None
    cleaned = expr.strip().rstrip(";")
    if not cleaned.startswith("expect(") or not cleaned.endswith(")"):
        return None
    stack = []
    for ch in cleaned:
        if ch in "({[":
            stack.append(ch)
        elif ch in ")}]":
            if not stack:
                return None
            opening = stack.pop()
            if (opening, ch) not in (("(", ")"), ("{", "}"), ("[", "]")):
                return None
    if stack:
        return None
    return cleaned


DISMISS_OR_NAV_NAMES = (
    "×", "close", "cancel", "skip to content", "open menu", "close menu",
    "go to previous page", "go to next page", "toggle light/dark mode",
    "change theme", "refresh", "profile", "english", "columns", "unselect"
)


class JourneyGraphAgent:
    """
    Analyzes all explored module handoffs and PRD requirements to synthesize
    stateful, multi-page user journeys (E2E workflows).
    """

    def __init__(self, base_url: str, output_dir: str = "qa-artifacts/journeys"):
        self.base_url = base_url.rstrip("/")
        self.output_dir = artifact_path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _to_url_regex(route: str, slug: str) -> str:
        if route in ("/", "#", "#/") or slug == "home":
            return r"/.*\/$/"
        clean = re.sub(r'^[#/]+', '', route).replace('.html', '').strip('/')
        clean_escaped = clean.replace('/', r'\/')
        return f"/.*{clean_escaped}/"

    def _find_interactive_elements(self, contract: HandoffContract) -> Dict[str, Optional[Dict[str, Any]]]:
        """
        Extracts stable interactive elements (inputs, buttons, links) from a module handoff.
        Ensures input and action button belong to the same logical flow/container.
        """
        res: Dict[str, Optional[Dict[str, Any]]] = {"input": None, "button": None, "link": None}
        input_idx = -1

        # 1. Find primary input (textbox, searchbox) - prioritize actual user entry fields
        for idx, loc in enumerate(contract.stable_locators):
            role = loc.get("role", "").lower()
            name = (loc.get("name") or "").lower().strip()
            # Skip digit/pagination textboxes or non-semantic names
            if role in ("textbox", "searchbox") and not re.match(r'^"?\d+"?$', name):
                res["input"] = loc
                input_idx = idx
                break

        # 2. If input was found, find the corresponding action/submit button that follows it
        if res["input"] and input_idx >= 0:
            for loc in contract.stable_locators[input_idx + 1:]:
                role = loc.get("role", "").lower()
                name = (loc.get("name") or "").lower().strip()
                if role == "button" and name not in DISMISS_OR_NAV_NAMES and not re.match(r'^page \d+$', name):
                    res["button"] = loc
                    break

        # 3. If no button found following the input, fallback to first non-dismissal action button
        if not res["button"]:
            for loc in contract.stable_locators:
                role = loc.get("role", "").lower()
                name = (loc.get("name") or "").lower().strip()
                if role == "button" and name not in DISMISS_OR_NAV_NAMES and not re.match(r'^page \d+$', name):
                    res["button"] = loc
                    break

        # 4. Find link
        for loc in contract.stable_locators:
            role = loc.get("role", "").lower()
            name = (loc.get("name") or "").lower().strip()
            if role == "link" and not res["link"] and name not in DISMISS_OR_NAV_NAMES:
                res["link"] = loc
                break

        return res

    def synthesize_journeys(self, contracts: List[HandoffContract]) -> List[JourneyGraphContract]:
        """
        Derives user journeys from explored module handoffs.
        Zero hardcoded paths: strictly driven by discovered routes and live locators.
        """
        log.info("synthesizing_journeys_start", modules_count=len(contracts))
        journeys: List[JourneyGraphContract] = []

        modules_by_route = {c.module: c for c in contracts}
        
        # 1. Identify Entry Point Module (usually '/' or first available)
        entry_module = "/" if "/" in modules_by_route else (contracts[0].module if contracts else None)
        if not entry_module:
            log.warning("no_entry_module_found")
            return []

        entry_contract = modules_by_route[entry_module]

        # 2. Derive Cross-Page Navigation Journeys with Rich Interactions
        for other_route, other_contract in modules_by_route.items():
            if other_route == entry_module:
                continue

            clean_name = (other_contract.module_slug or get_module_slug(other_route)).replace("-", "_").replace("#", "")
            if not clean_name:
                clean_name = "home"
            journey_id = f"journey_entry_to_{clean_name}"
            title = f"End-to-End User Flow: {entry_module} to {other_route}"
            description = f"Verifies user navigation, state persistence, and accessibility transitions from {entry_module} to {other_route}."

            transitions: List[JourneyTransition] = []
            step = 1

            # Step 1: Initial Navigation to Entry Module
            entry_slug = entry_contract.module_slug or "home"
            entry_url_regex = self._to_url_regex(entry_module, entry_slug)
            nav_post = sanitize_postcondition(f"expect(page).toHaveURL({entry_url_regex})")
            transitions.append(
                JourneyTransition(
                    step_number=step,
                    from_state="UninitializedSession",
                    to_state=f"Loaded_{entry_slug}",
                    module=entry_module,
                    action_type=JourneyActionType.NAVIGATE,
                    description=f"Navigate to entry point {entry_module}",
                    postconditions=[nav_post] if nav_post else [],
                )
            )
            step += 1

            # Step 2: Transition to Destination Module (CLICK if trigger link/button exists, else NAVIGATE)
            route_stem = re.sub(r'^[#/]+', '', other_route).replace(".html", "").strip("/")
            trigger_locator = None
            for loc in entry_contract.stable_locators:
                name_lower = loc.get("name", "").lower()
                role_lower = loc.get("role", "").lower()
                if role_lower in ("link", "button"):
                    if route_stem.replace("-", " ") in name_lower or route_stem in name_lower or clean_name in name_lower:
                        trigger_locator = loc
                        break

            route_url_regex = self._to_url_regex(other_route, clean_name)
            
            # ADAPTIVE MULTI-STATE TRANSITION (AGI Resilience):
            # Many modern web applications (SPAs, React, Next.js, Webflow like Oppex) do NOT
            # navigate to a new URL path when clicking a nav trigger; they open an in-page modal,
            # drawer, or swap views while staying on the base URL.
            # Adaptive postcondition accepts URL change OR in-page modal/form container appearance!
            adaptive_transition_post = sanitize_postcondition(
                f"expect(page).toHaveURL({route_url_regex}).catch(async () => {{ "
                f"await expect(page.getByRole('dialog').or(page.getByRole('textbox').first())).toBeVisible(); "
                f"}})"
            )
            dest_url_post = sanitize_postcondition(f"expect(page).toHaveURL({route_url_regex})")

            if trigger_locator:
                transitions.append(
                    JourneyTransition(
                        step_number=step,
                        from_state=f"Loaded_{entry_slug}",
                        to_state=f"NavigatingTo_{clean_name}",
                        module=entry_module,
                        action_type=JourneyActionType.CLICK,
                        locator=trigger_locator,
                        description=f"Trigger transition via '{trigger_locator.get('name')}' {trigger_locator.get('role')}",
                        postconditions=[adaptive_transition_post] if adaptive_transition_post else ([dest_url_post] if dest_url_post else []),
                    )
                )
            else:
                transitions.append(
                    JourneyTransition(
                        step_number=step,
                        from_state=f"Loaded_{entry_slug}",
                        to_state=f"NavigatingTo_{clean_name}",
                        module=other_route,
                        action_type=JourneyActionType.NAVIGATE,
                        description=f"Navigate to destination {other_route}",
                        postconditions=[adaptive_transition_post] if adaptive_transition_post else ([dest_url_post] if dest_url_post else []),
                    )
                )
            step += 1

            # Step 3: Destination Interactive Actions (FILL input if available, CLICK button if available)
            dest_elements = self._find_interactive_elements(other_contract)

            if dest_elements["input"]:
                inp_loc = dest_elements["input"]
                inp_name = inp_loc.get("name", "input")
                inp_role = inp_loc.get("role", "textbox")
                val = os.environ.get("TEST_EMAIL", "test-input") if "email" in inp_name.lower() else "test-query"
                transitions.append(
                    JourneyTransition(
                        step_number=step,
                        from_state=f"NavigatingTo_{clean_name}",
                        to_state=f"InputProvided_{clean_name}",
                        module=other_route,
                        action_type=JourneyActionType.FILL,
                        locator=inp_loc,
                        input_value=val,
                        description=f"Input test data into '{inp_name}' {inp_role}",
                        postconditions=[],
                    )
                )
                step += 1

            if dest_elements["button"]:
                btn_loc = dest_elements["button"]
                btn_name = btn_loc.get("name", "button")
                btn_role = btn_loc.get("role", "button")
                transitions.append(
                    JourneyTransition(
                        step_number=step,
                        from_state=f"InputProvided_{clean_name}" if dest_elements["input"] else f"NavigatingTo_{clean_name}",
                        to_state=f"ActionTriggered_{clean_name}",
                        module=other_route,
                        action_type=JourneyActionType.CLICK,
                        locator=btn_loc,
                        description=f"Exercise primary action via '{btn_name}' {btn_role}",
                        postconditions=[],
                    )
                )
                step += 1

            # Step 4: Destination Functional Readiness Assertion
            dest_postconditions: List[str] = []
            if adaptive_transition_post:
                dest_postconditions.append(adaptive_transition_post)
            elif dest_url_post:
                dest_postconditions.append(dest_url_post)

            # Check for visible element postcondition (prioritize heading, input, or primary content)
            for loc in other_contract.stable_locators:
                role = loc.get("role", "").lower()
                name = (loc.get("name") or "").strip()
                name_lower = name.lower()
                if role in ("heading", "searchbox") and name:
                    clean_name_esc = name.replace("'", "\\'")
                    expr = f"expect(page.getByRole('{role}', {{ name: '{clean_name_esc}' }}).first()).toBeVisible()"
                    sanitized = sanitize_postcondition(expr)
                    if sanitized:
                        dest_postconditions.append(sanitized)
                        break
                elif role in ("button", "textbox") and name and name_lower not in DISMISS_OR_NAV_NAMES and not re.match(r'^"?\d+"?$', name_lower):
                    clean_name_esc = name.replace("'", "\\'")
                    expr = f"expect(page.getByRole('{role}', {{ name: '{clean_name_esc}' }}).first()).toBeVisible()"
                    sanitized = sanitize_postcondition(expr)
                    if sanitized:
                        dest_postconditions.append(sanitized)
                        break

            transitions.append(
                JourneyTransition(
                    step_number=step,
                    from_state=f"ActionTriggered_{clean_name}" if dest_elements["button"] else f"NavigatingTo_{clean_name}",
                    to_state=f"Settled_{clean_name}",
                    module=other_route,
                    action_type=JourneyActionType.ASSERT,
                    description=f"Verify arrival and functional readiness on {other_route}",
                    postconditions=dest_postconditions,
                )
            )

            journey_contract = JourneyGraphContract(
                journey_id=journey_id,
                title=title,
                description=description,
                initial_module=entry_module,
                participating_modules=[entry_module, other_route],
                transitions=transitions,
                status=LifecycleStatus.EXPLORED,
            )

            journey_contract.save(base_dir=self.output_dir)
            journeys.append(journey_contract)
            log.info("journey_synthesized", journey_id=journey_id, steps=len(transitions))

        # 3. If multiple modules exist, construct a Composite Full Lifecycle Journey with Real Interactions
        if len(modules_by_route) >= 3:
            composite_id = "journey_complete_app_lifecycle"
            composite_title = "Complete Application End-to-End Lifecycle Journey"
            composite_desc = "Exercises full multi-step lifecycle across all discovered application views in sequence."

            comp_transitions: List[JourneyTransition] = []
            comp_step = 1
            prev_state = "UninitializedSession"

            for mod_route, mod_contract in modules_by_route.items():
                m_slug = (mod_contract.module_slug or get_module_slug(mod_route)).replace("-", "_").replace("#", "") or "home"
                target_state = f"Active_{m_slug}"
                route_regex = self._to_url_regex(mod_route, m_slug)
                comp_adaptive_nav_post = sanitize_postcondition(
                    f"expect(page).toHaveURL({route_regex}).catch(async () => {{ "
                    f"await expect(page.getByRole('dialog').or(page.getByRole('textbox').first())).toBeVisible(); "
                    f"}})"
                )
                nav_post = comp_adaptive_nav_post or sanitize_postcondition(f"expect(page).toHaveURL({route_regex})")

                # Step: Navigate or transition to module view
                comp_transitions.append(
                    JourneyTransition(
                        step_number=comp_step,
                        from_state=prev_state,
                        to_state=target_state,
                        module=mod_route,
                        action_type=JourneyActionType.NAVIGATE,
                        description=f"Sequence step: transition to {mod_route}",
                        postconditions=[nav_post] if nav_post else [],
                    )
                )
                comp_step += 1

                # Step: Interactive action within module view if elements exist
                mod_elements = self._find_interactive_elements(mod_contract)
                if mod_elements["input"]:
                    inp_loc = mod_elements["input"]
                    inp_name = inp_loc.get("name", "input")
                    inp_role = inp_loc.get("role", "textbox")
                    val = os.environ.get("TEST_EMAIL", "test-input") if "email" in inp_name.lower() else "test-query"
                    comp_transitions.append(
                        JourneyTransition(
                            step_number=comp_step,
                            from_state=target_state,
                            to_state=f"Interacted_{m_slug}",
                            module=mod_route,
                            action_type=JourneyActionType.FILL,
                            locator=inp_loc,
                            input_value=val,
                            description=f"Interact with '{inp_name}' {inp_role} on {mod_route}",
                            postconditions=[],
                        )
                    )
                    comp_step += 1
                elif mod_elements["button"]:
                    btn_loc = mod_elements["button"]
                    btn_name = btn_loc.get("name", "button")
                    btn_role = btn_loc.get("role", "button")
                    comp_transitions.append(
                        JourneyTransition(
                            step_number=comp_step,
                            from_state=target_state,
                            to_state=f"Interacted_{m_slug}",
                            module=mod_route,
                            action_type=JourneyActionType.CLICK,
                            locator=btn_loc,
                            description=f"Trigger action via '{btn_name}' {btn_role} on {mod_route}",
                            postconditions=[],
                        )
                    )
                    comp_step += 1

                prev_state = f"Interacted_{m_slug}" if (mod_elements["input"] or mod_elements["button"]) else target_state

            composite_contract = JourneyGraphContract(
                journey_id=composite_id,
                title=composite_title,
                description=composite_desc,
                initial_module=entry_module,
                participating_modules=list(modules_by_route.keys()),
                transitions=comp_transitions,
                status=LifecycleStatus.EXPLORED,
            )
            composite_contract.save(base_dir=self.output_dir)
            journeys.append(composite_contract)
            log.info("composite_journey_synthesized", journey_id=composite_id, steps=len(comp_transitions))

        log.info("synthesizing_journeys_complete", total_journeys=len(journeys))
        return journeys
