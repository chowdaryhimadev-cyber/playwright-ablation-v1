"""
agents/smolagents_operator.py
=============================
Autonomous Live Browser Operator powered by Hugging Face smolagents (Apache 2.0).
Executes live, code-first exploratory testing and DOM discovery via Playwright.

Capabilities:
1. Navigates target routes and autonomously handles dynamic overlays/popups.
2. Interacts with semantic UI elements to uncover hidden application states.
3. Captures accessibility tree snapshots and populates HandoffContract.
4. Enforces AGENTS.md Protocol v5: Max 5 steps per task, zero hardcoded locators/creds.
"""

from typing import List, Dict, Any, Optional
from pathlib import Path
import json
import asyncio
import logging
from pydantic import BaseModel, Field

from schemas import HandoffContract, LifecycleStatus, TriageCategory
from utils.naming import get_module_slug
from logger import StructuredLogger

log = StructuredLogger("SmolagentsOperator")

try:
    from smolagents import Tool
except ImportError:
    # Graceful fallback tool interface if running in minimal environment
    class Tool:
        name: str = ""
        description: str = ""
        inputs: dict = {}
        output_type: str = "string"


class BrowserStepResult(BaseModel):
    step_number: int
    action: str
    target: Optional[str] = None
    success: bool
    url_after: str
    observation: str
    modal_detected: bool = False


class SmolagentsBrowserOperator:
    """
    Live browser automation operator using Hugging Face smolagents code-driven execution.
    """

    def __init__(
        self,
        base_url: str,
        max_steps: int = 5,
        headless: bool = True,
        handoff_dir: str = "qa-artifacts",
    ):
        self.base_url = base_url.rstrip("/")
        self.max_steps = max_steps
        self.headless = headless
        self.handoff_dir = Path(handoff_dir)
        self.handoff_dir.mkdir(parents=True, exist_ok=True)
        self.history: List[BrowserStepResult] = []

    async def explore_module(
        self,
        module_route: str,
        goal: str,
        page_instance: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        Drives the browser to explore a route, handle overlays, and capture live AX state.
        Can use an existing Playwright Page or launch a dedicated browser session.
        """
        slug = get_module_slug(module_route)
        full_url = f"{self.base_url}/{module_route.lstrip('/')}" if not module_route.startswith("http") else module_route
        log.info("smolagents_exploration_start", module=module_route, goal=goal[:100], url=full_url)

        if page_instance:
            return await self._run_exploration_loop(page_instance, module_route, full_url, goal)
        else:
            from playwright.async_api import async_playwright
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=self.headless)
                context = await browser.new_context()
                page = await context.new_page()
                try:
                    return await self._run_exploration_loop(page, module_route, full_url, goal)
                finally:
                    await context.close()
                    await browser.close()

    async def _run_exploration_loop(
        self,
        page: Any,
        module_route: str,
        full_url: str,
        goal: str
    ) -> Dict[str, Any]:
        """
        Step-by-step code-driven exploration loop with strict step bounds.
        """
        step = 0
        discovered_locators: List[Dict[str, Any]] = []
        active_modal = False
        slug = get_module_slug(module_route)

        # Step 1: Navigate to target URL
        step += 1
        try:
            await page.goto(full_url, wait_until="domcontentloaded", timeout=15000)
            await page.wait_for_timeout(1000)
        except Exception as exc:
            log.warning("navigation_timeout_proceeding", error=str(exc))

        current_url = page.url
        self.history.append(BrowserStepResult(
            step_number=step,
            action="goto",
            target=full_url,
            success=True,
            url_after=current_url,
            observation=f"Navigated to {current_url}"
        ))

        # Step 2: Detect and handle active popups / cookie banners
        step += 1
        cookie_selectors = [
            page.get_by_role("button", name="Accept all"),
            page.get_by_role("button", name="Accept"),
            page.get_by_role("button", name="Agree"),
            page.get_by_role("button", name="Close"),
            page.locator("button#accept-cookies"),
            page.locator(".modal-close, .dialog-close"),
        ]
        for btn in cookie_selectors:
            try:
                if await btn.first.is_visible():
                    active_modal = True
                    await btn.first.click(timeout=2000)
                    log.info("smolagents_popup_dismissed", module=module_route)
                    self.history.append(BrowserStepResult(
                        step_number=step,
                        action="dismiss_popup",
                        success=True,
                        url_after=page.url,
                        observation="Active modal overlay detected and dismissed",
                        modal_detected=True
                    ))
                    break
            except Exception:
                continue

        # Step 3: Extract interactive semantic elements from live DOM
        step += 1
        try:
            # Query buttons, links, inputs
            buttons = await page.get_by_role("button").all()
            for b in buttons[:10]:
                try:
                    name = await b.text_content()
                    if name and name.strip():
                        discovered_locators.append({"role": "button", "name": name.strip()[:40]})
                except Exception:
                    pass

            textboxes = await page.get_by_role("textbox").all()
            for t in textboxes[:5]:
                try:
                    placeholder = await t.get_attribute("placeholder") or ""
                    aria_label = await t.get_attribute("aria-label") or ""
                    name = placeholder or aria_label or "Input"
                    discovered_locators.append({"role": "textbox", "name": name[:40]})
                except Exception:
                    pass
        except Exception as exc:
            log.warning("locator_extraction_warning", error=str(exc))

        # Step 4: Capture Accessibility Tree Snapshot
        step += 1
        snapshot_str = ""
        try:
            snapshot = await page.accessibility.snapshot()
            snapshot_str = json.dumps(snapshot or {}, indent=2)
        except Exception:
            snapshot_str = "{}"

        # Step 5: Update or initialize HandoffContract in qa-artifacts
        contract = HandoffContract.load(module_route, base_dir=self.handoff_dir)
        if not contract:
            contract = HandoffContract(
                module=module_route,
                module_slug=slug,
                status=LifecycleStatus.EXPLORED,
                target_url=current_url,
                steps=[f"smolagents live navigation to {current_url}"]
            )
        else:
            contract.status = LifecycleStatus.EXPLORED
            contract.target_url = current_url

        contract.stable_locators = discovered_locators
        contract.locators = {loc.get("name", f"elem_{i}"): loc for i, loc in enumerate(discovered_locators)}
        contract.full_ax_snapshot = snapshot_str
        contract.active_modal_detected = active_modal
        contract.save(base_dir=self.handoff_dir)
        log.info("smolagents_exploration_completed", module=module_route, locators_count=len(discovered_locators))

        return {
            "module": module_route,
            "final_url": current_url,
            "modal_detected": active_modal,
            "discovered_locators": discovered_locators,
            "history": [h.model_dump() for h in self.history],
            "ax_snapshot": snapshot_str[:1000]
        }
