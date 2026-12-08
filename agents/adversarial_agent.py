"""
agents/adversarial_agent.py — Adversarial QA & Chaos Testing Engine
===================================================================
Protocol v5 Architecture (Phase 3 of 2026 Vision):
1. Ingests HandoffContracts containing live Accessibility Tree snapshots and stable locators.
2. Deterministically synthesizes ChaosScenarioModel entries across 3 core vectors:
   - BOUNDARY_FUZZING: Empty, oversized, XSS/SQLi probes, and malformed input vectors.
   - RACE_CONDITION: Concurrent / rapid double-clicks on primary action buttons.
   - NETWORK_CHAOS: Simulated HTTP 500 / 403 API responses on live network endpoints.
3. Adheres to AGENTS.md Protocol v5: Zero Locator Hallucination, Zero Static Data, Strict Typing.
"""

from __future__ import annotations

import re
from typing import List, Dict, Any, Optional, Union
from pathlib import Path
from engine.run_workspace import artifact_path

from logger import StructuredLogger
from schemas import (
    HandoffContract,
    AdversarialContract,
    ChaosScenarioModel,
    ChaosCategory,
    LifecycleStatus,
)

log = StructuredLogger("AdversarialAgent")


class AdversarialAgent:
    """
    Synthesizes deterministic chaos scenarios from module Accessibility Tree snapshots.
    Zero hallucination: only targets locators confirmed present in live DOM observation.
    """

    def __init__(self, artifacts_dir: Optional[Union[str, Path]] = None):
        self.artifacts_dir = artifact_path(artifacts_dir) if artifacts_dir else None

    def synthesize_scenarios(self, contract: HandoffContract) -> AdversarialContract:
        """
        Extracts boundary fuzzing, network chaos, and race condition scenarios
        for a discovered module and serializes an AdversarialContract.
        """
        module = contract.module
        module_slug = contract.module_slug or module.strip("/").replace(".", "_") or "home"
        scenarios: List[ChaosScenarioModel] = []

        log.info("synthesize_chaos_start", module=module, locators=len(contract.stable_locators))

        # 1. Boundary & Injection Fuzzing for Input Controls
        input_locators = [
            loc for loc in contract.stable_locators
            if loc.get("role") in ("textbox", "searchbox", "combobox", "spinbutton")
        ]

        for idx, loc in enumerate(input_locators):
            name = loc.get("name", "") or f"input_{idx}"
            clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", name.lower()).strip("_") or f"field_{idx}"

            # Vector A: Empty input boundary
            scenarios.append(ChaosScenarioModel(
                scenario_id=f"fuzz_empty_{clean_name}_{idx}",
                category=ChaosCategory.BOUNDARY_FUZZING,
                module=module,
                target_locator=loc,
                fuzz_vector="",
                description=f"Submit empty value into '{name}' input control to verify validation requirement",
                expected_resilience="Form indicates required field validation or retains stable DOM without crashing"
            ))

            # Vector B: Extreme length boundary (5,000 characters)
            scenarios.append(ChaosScenarioModel(
                scenario_id=f"fuzz_overflow_{clean_name}_{idx}",
                category=ChaosCategory.BOUNDARY_FUZZING,
                module=module,
                target_locator=loc,
                fuzz_vector="A" * 5000,
                description=f"Inject 5,000-character payload into '{name}' to test buffer and rendering limits",
                expected_resilience="Input is clamped or validation rejects length gracefully without UI breakage"
            ))

            # Vector C: Injection / XSS boundary probe
            scenarios.append(ChaosScenarioModel(
                scenario_id=f"fuzz_injection_{clean_name}_{idx}",
                category=ChaosCategory.BOUNDARY_FUZZING,
                module=module,
                target_locator=loc,
                fuzz_vector="<script>alert(1)</script>' OR '1'='1",
                description=f"Inject sanitization probe into '{name}' to verify script tags are escaped",
                expected_resilience="Input is sanitized/escaped and no unexpected script execution occurs"
            ))

            # Vector D: Format boundary (for email or number fields)
            if "email" in name.lower():
                scenarios.append(ChaosScenarioModel(
                    scenario_id=f"fuzz_malformed_email_{clean_name}_{idx}",
                    category=ChaosCategory.BOUNDARY_FUZZING,
                    module=module,
                    target_locator=loc,
                    fuzz_vector="not-an-email-address",
                    description=f"Inject malformed email string into '{name}'",
                    expected_resilience="Form shows invalid email format message"
                ))

        # 2. Race Condition / Rapid Sequential Action Triggers
        EXCLUDED_BUTTONS = (
            "skip to content", "open menu", "close menu", "menu",
            "go to previous page", "go to next page", "next page", "previous page",
            "unselect", "select all"
        )

        action_buttons = [
            loc for loc in contract.stable_locators
            if loc.get("role") == "button"
            and (loc.get("name") or "").strip().lower() not in EXCLUDED_BUTTONS
            and any(kw in (loc.get("name") or "").lower() for kw in (
                "login", "sign in", "submit", "subscribe", "download", "pay", "checkout", "search", "register", "export", "create", "save", "delete", "filter"
            ))
        ]

        # If no specific keyword buttons matched, take up to 2 interactive buttons excluding navigation / dismiss
        if not action_buttons:
            action_buttons = [
                loc for loc in contract.stable_locators
                if loc.get("role") == "button"
                and (loc.get("name") or "").strip().lower() not in EXCLUDED_BUTTONS
            ][:2]

        for idx, btn in enumerate(action_buttons[:3]):
            bname = btn.get("name", "") or f"action_{idx}"
            clean_bname = re.sub(r"[^a-zA-Z0-9_]", "_", bname.lower()).strip("_") or f"btn_{idx}"
            scenarios.append(ChaosScenarioModel(
                scenario_id=f"race_double_click_{clean_bname}_{idx}",
                category=ChaosCategory.RACE_CONDITION,
                module=module,
                target_locator=btn,
                fuzz_vector="RAPID_DOUBLE_DISPATCH",
                description=f"Rapidly dispatch concurrent clicks to '{bname}' to verify idempotency and debouncing",
                expected_resilience="Button disables or rejects duplicate action; no dual-submission occurs"
            ))

        # 3. Network Chaos & Error State Resiliency
        # Extract live endpoints captured during exploration or configured in api_fixtures
        network_endpoints = []
        if contract.dom_observation:
            network_endpoints.extend(contract.dom_observation.get("network_endpoints", []))
        if contract.api_fixtures:
            for fix in contract.api_fixtures:
                if fix.setup_endpoint:
                    network_endpoints.append(fix.setup_endpoint)

        clean_endpoints = list(dict.fromkeys([
            ep.split("?")[0] for ep in network_endpoints
            if ep and not ep.endswith((".js", ".css", ".png", ".jpg", ".woff2", ".svg"))
        ]))[:2]

        for idx, ep in enumerate(clean_endpoints):
            clean_ep_slug = re.sub(r"[^a-zA-Z0-9_]", "_", ep.strip("/").lower()) or f"route_{idx}"
            scenarios.append(ChaosScenarioModel(
                scenario_id=f"network_fault_500_{clean_ep_slug}_{idx}",
                category=ChaosCategory.NETWORK_CHAOS,
                module=module,
                target_locator={"endpoint": ep},
                fuzz_vector="HTTP_500_INTERNAL_SERVER_ERROR",
                description=f"Mock route {ep} responding with HTTP 500 to verify graceful UI error presentation",
                expected_resilience="Page renders error banner or retains view stability without silent blank crash"
            ))

        adv_contract = AdversarialContract(
            contract_id=f"adv_{module_slug}",
            module=module,
            module_slug=module_slug,
            scenarios=scenarios,
            status=LifecycleStatus.GENERATED if scenarios else LifecycleStatus.UNEXPLORED,
        )

        saved_path = adv_contract.save(base_dir=self.artifacts_dir)
        log.info(
            "synthesize_chaos_complete",
            module=module,
            scenarios_count=len(scenarios),
            path=str(saved_path),
        )
        return adv_contract

    # Alias for orchestrator compatibility
    synthesize_adversarial_scenarios = synthesize_scenarios
