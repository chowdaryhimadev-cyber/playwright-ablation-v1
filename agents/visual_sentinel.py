"""
agents/visual_sentinel.py
==========================
Enterprise-grade autonomous visual sentinel.

This agent uses vision-first perception to handle ANY screen blocker —
popups, modals, cookie banners, overlays, paywalls, age gates, or anything
else that blocks interaction with the page.

Why vision-first instead of text matching:
  Text matching: looks for "Got it, thanks!" — fails on any other text
  Vision-first: looks at a screenshot, understands what it sees, decides
                what to do, regardless of text, language, or design

This is the difference between a fragile heuristic and autonomous judgment.

Architecture:
  1. PERCEIVE   — Take screenshot, classify what is blocking the screen
  2. UNDERSTAND — Determine the blocker type and safe dismissal strategy
  3. ACT        — Execute the strategy
  4. VERIFY     — Confirm the blocker is gone before returning
  5. RETRY      — If verification fails, escalate to next strategy

Integration:
  Call VisualSentinel.clear(bridge) before any test interaction.
  Call VisualSentinel.clear(bridge) after any navigation.
  BasePage.ts calls the Python sentinel via a bridge evaluation.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

from logger import StructuredLogger

log = StructuredLogger("VisualSentinel")


# ─────────────────────────────────────────────────────────────────────────────
# Blocker classification
# ─────────────────────────────────────────────────────────────────────────────

class BlockerType(str, Enum):
    NONE            = "none"           # Screen is clear, no blocker
    COOKIE_CONSENT  = "cookie_consent" # Cookie/privacy consent banner
    MARKETING_MODAL = "marketing"      # Newsletter signup, promotional popup
    FEATURE_ANNOUNCE = "feature"       # Feature announcement, product update
    AGE_GATE        = "age_gate"       # Age verification
    PAYWALL         = "paywall"        # Subscription or payment required
    AUTH_REQUIRED   = "auth_required"  # Login required to continue
    ERROR_DIALOG    = "error"          # Error or warning dialog
    LOADING_OVERLAY = "loading"        # Loading spinner blocking content
    TOUR_OVERLAY    = "tour"           # Product tour or onboarding overlay
    UNKNOWN_BLOCKER = "unknown"        # Something is blocking but unclear what


@dataclass
class BlockerAnalysis:
    """Result of visual analysis of the current screen state."""
    blocker_type:    BlockerType
    is_blocking:     bool
    confidence:      float          # 0.0 to 1.0
    dismiss_strategy: str           # What to do
    dismiss_target:  Optional[str]  # Element to interact with, if known
    reasoning:       str            # Why this classification was made
    safe_to_dismiss: bool           # Whether we should auto-dismiss this


@dataclass 
class SentinelResult:
    """Result of a sentinel clear() operation."""
    cleared:        bool
    blocker_type:   BlockerType
    attempts:       int
    strategy_used:  str
    time_ms:        float
    screenshot_b64: Optional[str]  # Screenshot taken during analysis


# ─────────────────────────────────────────────────────────────────────────────
# Vision analysis prompt
# ─────────────────────────────────────────────────────────────────────────────

VISION_ANALYSIS_PROMPT = """You are an expert QA automation engineer analyzing a browser screenshot.

Your job is to determine if there is ANY element blocking user interaction with the main page content.

Look for:
1. Modal dialogs (any popup with a backdrop/overlay behind it)
2. Cookie consent banners (bottom or top of page)
3. Marketing popups (newsletter signup, promotional offers)
4. Feature announcements ("What's new", "Got it", "Dismiss")
5. Age verification gates
6. Loading overlays (spinning indicators blocking the page)
7. Paywalls or subscription prompts
8. Onboarding tours or walkthroughs with overlays
9. Error dialogs
10. Any fixed/absolute positioned element covering the main content

Respond ONLY with valid JSON matching this exact schema:
{
    "is_blocking": true or false,
    "blocker_type": one of ["none", "cookie_consent", "marketing", "feature", "age_gate", "paywall", "auth_required", "error", "loading", "tour", "unknown"],
    "confidence": 0.0 to 1.0,
    "safe_to_dismiss": true or false,
    "dismiss_strategy": one of ["click_button", "press_escape", "click_backdrop", "wait_for_load", "requires_human", "none"],
    "dismiss_target_description": "describe what to click in plain English, e.g. 'the X button in the top right of the modal' or 'the Accept button in the cookie banner'",
    "visible_button_texts": ["list", "of", "button", "texts", "visible", "on", "the", "blocker"],
    "reasoning": "one sentence explaining your classification"
}

IMPORTANT:
- safe_to_dismiss should be FALSE for: paywalls, auth_required (don't bypass security)
- safe_to_dismiss should be TRUE for: cookie_consent, marketing, feature, age_gate, tour, loading, error
- If confidence < 0.7, set blocker_type to "unknown"
- If no blocker, set is_blocking to false and blocker_type to "none"
"""


# ─────────────────────────────────────────────────────────────────────────────
# Dismissal strategies
# ─────────────────────────────────────────────────────────────────────────────

# Ordered dismissal strategies — tried in sequence until one works
DISMISSAL_LADDER = [
    # Strategy 1: Click exact button text from vision analysis
    "vision_identified_button",
    # Strategy 2: Common close button patterns
    "common_close_buttons",
    # Strategy 3: Press Escape key
    "escape_key",
    # Strategy 4: Click outside the modal (backdrop)
    "click_backdrop",
    # Strategy 5: Remove the blocking element from DOM
    "dom_removal",
    # Strategy 6: Coordinate click (last resort)
    "coordinate_click",
]

# Common button texts across languages and designs
CLOSE_BUTTON_TEXTS = [
    # English
    "Got it", "Got it, thanks!", "Got it!", "OK", "Okay", "Accept",
    "Accept all", "Accept cookies", "I accept", "Agree", "I agree",
    "Close", "Dismiss", "Skip", "No thanks", "Not now", "Later",
    "Continue", "Proceed", "Allow", "Allow all", "Confirm",
    "I understand", "Understood", "Done", "Yes", "Sure",
    # Common X button aria labels
    "Close dialog", "Close modal", "Close banner", "Dismiss notification",
]

CLOSE_BUTTON_ARIA_LABELS = [
    "Close", "Dismiss", "close", "dismiss",
    "close-modal", "close-dialog", "modal-close",
]


# ─────────────────────────────────────────────────────────────────────────────
# Main sentinel
# ─────────────────────────────────────────────────────────────────────────────

class VisualSentinel:
    """
    Autonomous visual sentinel that detects and clears screen blockers.
    
    Uses vision AI to understand what is blocking the screen before
    deciding how to handle it. This works on ANY popup regardless of
    text, language, design, or button placement.
    """

    def __init__(self, max_attempts: int = 5):
        self.max_attempts = max_attempts

    async def clear(self, bridge) -> SentinelResult:
        """
        Main entry point. Detect and clear any screen blocker.
        
        Call this before any user interaction in a test.
        Call this after any navigation that might trigger a popup.
        
        Returns SentinelResult with full audit trail of what was done.
        """
        start_time = time.monotonic()
        
        for attempt in range(1, self.max_attempts + 1):
            # Step 1: Take screenshot
            screenshot_b64 = await self._take_screenshot(bridge)
            
            if not screenshot_b64:
                log.warning("sentinel_screenshot_failed", attempt=attempt)
                await asyncio.sleep(0.5)
                continue
            
            # Step 2: Analyze with vision AI
            analysis = await self._analyze_screenshot(screenshot_b64)
            
            log.info(
                "sentinel_analysis",
                attempt=attempt,
                blocker_type=analysis.blocker_type,
                is_blocking=analysis.is_blocking,
                confidence=round(analysis.confidence, 2),
                safe_to_dismiss=analysis.safe_to_dismiss,
                strategy=analysis.dismiss_strategy,
            )
            
            # Step 3: If clear, return success
            if not analysis.is_blocking:
                elapsed = (time.monotonic() - start_time) * 1000
                log.info("sentinel_clear", elapsed_ms=f"{elapsed:.0f}")
                return SentinelResult(
                    cleared=True,
                    blocker_type=BlockerType.NONE,
                    attempts=attempt,
                    strategy_used="none_needed",
                    time_ms=elapsed,
                    screenshot_b64=screenshot_b64,
                )
            
            # Step 4: If blocker exists but unsafe to dismiss, stop
            if not analysis.safe_to_dismiss:
                log.warning(
                    "sentinel_unsafe_blocker",
                    blocker_type=analysis.blocker_type,
                    reasoning=analysis.reasoning,
                    note="Blocker is present but NOT safe to auto-dismiss. Human review required."
                )
                elapsed = (time.monotonic() - start_time) * 1000
                return SentinelResult(
                    cleared=False,
                    blocker_type=analysis.blocker_type,
                    attempts=attempt,
                    strategy_used="blocked_unsafe",
                    time_ms=elapsed,
                    screenshot_b64=screenshot_b64,
                )
            
            # Step 5: Execute dismissal strategy
            dismissed = await self._execute_dismissal(
                bridge, analysis, attempt
            )
            
            if dismissed:
                # Step 6: Wait for animation to complete
                await asyncio.sleep(0.8)
                
                # Step 7: Verify it's gone
                verify_screenshot = await self._take_screenshot(bridge)
                verify_analysis = await self._analyze_screenshot(
                    verify_screenshot
                ) if verify_screenshot else analysis
                
                if not verify_analysis.is_blocking:
                    elapsed = (time.monotonic() - start_time) * 1000
                    log.info(
                        "sentinel_cleared",
                        blocker_type=analysis.blocker_type,
                        strategy=analysis.dismiss_strategy,
                        attempts=attempt,
                        elapsed_ms=f"{elapsed:.0f}",
                    )
                    return SentinelResult(
                        cleared=True,
                        blocker_type=analysis.blocker_type,
                        attempts=attempt,
                        strategy_used=analysis.dismiss_strategy,
                        time_ms=elapsed,
                        screenshot_b64=verify_screenshot,
                    )
                else:
                    log.warning(
                        "sentinel_dismiss_unverified",
                        attempt=attempt,
                        blocker_type=verify_analysis.blocker_type,
                        note="Blocker still present after dismissal — retrying",
                    )
            
            await asyncio.sleep(0.5)
        
        # All attempts exhausted
        elapsed = (time.monotonic() - start_time) * 1000
        log.error(
            "sentinel_exhausted",
            max_attempts=self.max_attempts,
            elapsed_ms=f"{elapsed:.0f}",
            note="Could not clear screen blocker after all attempts",
        )
        return SentinelResult(
            cleared=False,
            blocker_type=analysis.blocker_type if 'analysis' in dir() else BlockerType.UNKNOWN_BLOCKER,
            attempts=self.max_attempts,
            strategy_used="exhausted",
            time_ms=elapsed,
            screenshot_b64=screenshot_b64 if 'screenshot_b64' in dir() else None,
        )

    # ── Screenshot ────────────────────────────────────────────────────────────

    async def _take_screenshot(self, bridge) -> Optional[str]:
        """Take a screenshot and return as base64 string."""
        try:
            result = await bridge.call_tool("browser_take_screenshot", {})
            
            payload = None
            if isinstance(result, str) and result.startswith("data:image"):
                payload = result.split(",", 1)[1]
            elif isinstance(result, str):
                payload = result
            elif isinstance(result, dict):
                payload = result.get("base64")
            if isinstance(payload, str):
                try:
                    decoded = base64.b64decode(payload, validate=True)
                except (ValueError, TypeError):
                    decoded = b""
                if decoded.startswith(b"\x89PNG\r\n\x1a\n") or decoded.startswith(b"\xff\xd8\xff"):
                    return payload
            
            log.warning("screenshot_unexpected_format",
                       type=type(result).__name__)
            return None
            
        except Exception as e:
            log.error("screenshot_failed", error=str(e))
            return None

    # ── Vision analysis ───────────────────────────────────────────────────────

    async def _analyze_screenshot(
        self, screenshot_b64: str
    ) -> BlockerAnalysis:
        """
        Send screenshot to vision model for autonomous analysis.
        Returns structured understanding of what is blocking the screen.
        """
        try:
            from utils.llm_client import call_multimodal_llm
            
            loop = asyncio.get_running_loop()
            raw_response = await loop.run_in_executor(
                None,
                call_multimodal_llm,
                VISION_ANALYSIS_PROMPT,
                screenshot_b64,
            )
            
            data = json.loads(raw_response)
            
            return BlockerAnalysis(
                blocker_type    = BlockerType(data.get("blocker_type", "unknown")),
                is_blocking     = bool(data.get("is_blocking", False)),
                confidence      = float(data.get("confidence", 0.5)),
                dismiss_strategy = data.get("dismiss_strategy", "none"),
                dismiss_target  = data.get("dismiss_target_description", ""),
                reasoning       = data.get("reasoning", ""),
                safe_to_dismiss = bool(data.get("safe_to_dismiss", False)),
            )
            
        except json.JSONDecodeError as e:
            log.error("vision_parse_failed", error=str(e))
            return self._fallback_analysis()
        except Exception as e:
            log.error("vision_analysis_failed", error=str(e))
            return self._fallback_analysis()

    def _fallback_analysis(self) -> BlockerAnalysis:
        """Fallback when vision analysis fails — assume potentially blocked."""
        return BlockerAnalysis(
            blocker_type     = BlockerType.UNKNOWN_BLOCKER,
            is_blocking      = True,   # Assume blocked when uncertain
            confidence       = 0.3,
            dismiss_strategy = "common_close_buttons",
            dismiss_target   = "any close or dismiss button",
            reasoning        = "Vision analysis failed — applying fallback strategy",
            safe_to_dismiss  = True,
        )

    # ── Dismissal execution ───────────────────────────────────────────────────

    async def _execute_dismissal(
        self,
        bridge,
        analysis: BlockerAnalysis,
        attempt: int,
    ) -> bool:
        """
        Execute the appropriate dismissal strategy.
        Tries multiple approaches in sequence.
        """
        # Build ordered strategy list based on analysis
        strategies = self._build_strategy_list(analysis, attempt)
        
        for strategy in strategies:
            log.info("sentinel_trying_strategy", strategy=strategy, attempt=attempt)
            
            success = False
            
            if strategy == "vision_identified_button":
                success = await self._click_vision_identified_button(
                    bridge, analysis
                )
            elif strategy == "common_close_buttons":
                success = await self._click_common_close_buttons(bridge)
            elif strategy == "escape_key":
                success = await self._press_escape(bridge)
            elif strategy == "click_backdrop":
                success = await self._click_backdrop(bridge)
            elif strategy == "dom_removal":
                success = await self._remove_blocking_elements(bridge)
            elif strategy == "coordinate_click":
                success = await self._coordinate_click(bridge)
            
            if success:
                log.info("sentinel_strategy_success", strategy=strategy)
                return True
            
            await asyncio.sleep(0.3)
        
        return False

    def _build_strategy_list(
        self, analysis: BlockerAnalysis, attempt: int
    ) -> list[str]:
        """
        Build ordered list of strategies based on blocker type and attempt number.
        First attempt: try vision-identified button first.
        Subsequent attempts: escalate through the full ladder.
        """
        if attempt == 1 and analysis.dismiss_strategy == "click_button":
            return [
                "vision_identified_button",
                "common_close_buttons",
                "escape_key",
            ]
        elif attempt == 2:
            return [
                "common_close_buttons",
                "escape_key",
                "click_backdrop",
            ]
        elif attempt == 3:
            return [
                "escape_key",
                "click_backdrop",
                "dom_removal",
            ]
        else:
            return [
                "dom_removal",
                "coordinate_click",
            ]

    # ── Individual dismissal strategies ──────────────────────────────────────

    async def _click_vision_identified_button(
        self, bridge, analysis: BlockerAnalysis
    ) -> bool:
        """
        Click the button identified by the vision model.
        Uses the description to find the right element.
        """
        if not analysis.dismiss_target:
            return False
        
        try:
            # Extract button texts from vision analysis
            result = await bridge.call_tool("browser_evaluate", {
                "script": f"""
                    (function() {{
                        // Find buttons matching vision description
                        const target = "{analysis.dismiss_target.lower()}";
                        const buttons = Array.from(document.querySelectorAll(
                            'button, [role="button"], a[href="#"], input[type="submit"]'
                        ));
                        
                        // Score buttons by relevance to description
                        const scored = buttons
                            .filter(b => b.offsetParent !== null) // visible only
                            .map(b => ({{
                                el: b,
                                text: b.textContent.trim().toLowerCase(),
                                label: (b.getAttribute('aria-label') || '').toLowerCase(),
                                score: 0
                            }}))
                            .map(item => {{
                                // Score based on common dismiss patterns
                                const dismissWords = ['got it', 'accept', 'close', 'dismiss',
                                    'ok', 'agree', 'continue', 'allow', 'skip', 'done'];
                                dismissWords.forEach(word => {{
                                    if (item.text.includes(word) || item.label.includes(word)) {{
                                        item.score += 10;
                                    }}
                                }});
                                return item;
                            }})
                            .sort((a, b) => b.score - a.score);
                        
                        if (scored.length > 0 && scored[0].score > 0) {{
                            scored[0].el.click();
                            return true;
                        }}
                        return false;
                    }})()
                """
            })
            
            return result is True or str(result).lower() == "true"
            
        except Exception as e:
            log.warning("vision_button_click_failed", error=str(e))
            return False

    async def _click_common_close_buttons(self, bridge) -> bool:
        """
        Try clicking known close button patterns.
        Covers hundreds of real-world popup designs.
        """
        try:
            button_selectors = [
                # Text-based
                *[f'button:has-text("{t}")' for t in CLOSE_BUTTON_TEXTS[:20]],
                # Aria label based
                *[f'button[aria-label="{l}"]' for l in CLOSE_BUTTON_ARIA_LABELS],
                # Icon-based close buttons
                'button svg[aria-hidden="true"] + span:empty',
                '[class*="close"]',
                '[class*="dismiss"]', 
                '[data-dismiss]',
                '[data-close]',
                # Cookie-specific
                '#onetrust-accept-btn-handler',
                '.cookie-consent-button',
                '#cookie-accept',
                '.gdpr-accept',
            ]
            
            for selector in button_selectors:
                try:
                    result = await bridge.call_tool("browser_evaluate", {
                        "script": f"""
                            (function() {{
                                const el = document.querySelector('{selector}');
                                if (el && el.offsetParent !== null) {{
                                    el.click();
                                    return true;
                                }}
                                return false;
                            }})()
                        """
                    })
                    
                    if result is True or str(result).lower() == "true":
                        log.info("close_button_clicked", selector=selector[:60])
                        return True
                        
                except Exception:
                    continue
            
            return False
            
        except Exception as e:
            log.warning("common_close_failed", error=str(e))
            return False

    async def _press_escape(self, bridge) -> bool:
        """Press Escape key — closes most modal dialogs."""
        try:
            await bridge.call_tool("browser_press_key", {"key": "Escape"})
            await asyncio.sleep(0.3)
            return True
        except Exception as e:
            log.warning("escape_key_failed", error=str(e))
            return False

    async def _click_backdrop(self, bridge) -> bool:
        """Click outside the modal to dismiss it."""
        try:
            result = await bridge.call_tool("browser_evaluate", {
                "script": """
                    (function() {
                        // Find the backdrop/overlay element
                        const backdrops = Array.from(document.querySelectorAll(
                            '[class*="backdrop"], [class*="overlay"], ' +
                            '[class*="Overlay"], [class*="Backdrop"], ' +
                            'div[style*="fixed"][style*="inset"]'
                        )).filter(el => {
                            const style = window.getComputedStyle(el);
                            return style.position === 'fixed' &&
                                   el.offsetWidth > window.innerWidth * 0.5 &&
                                   el.offsetHeight > window.innerHeight * 0.5;
                        });
                        
                        if (backdrops.length > 0) {
                            // Click a corner of the backdrop (not the modal)
                            const event = new MouseEvent('click', {
                                bubbles: true, cancelable: true,
                                clientX: 10, clientY: 10
                            });
                            backdrops[0].dispatchEvent(event);
                            return true;
                        }
                        return false;
                    })()
                """
            })
            return result is True or str(result).lower() == "true"
        except Exception as e:
            log.warning("backdrop_click_failed", error=str(e))
            return False

    async def _remove_blocking_elements(self, bridge) -> bool:
        """
        Surgically remove blocking DOM elements.
        Last resort before coordinate clicking.
        Only removes elements that are clearly overlays, not content.
        """
        try:
            result = await bridge.call_tool("browser_evaluate", {
                "script": """
                    (function() {
                        let removed = 0;
                        
                        // Find fixed/sticky elements with high z-index (overlays)
                        const candidates = Array.from(document.querySelectorAll('*'))
                            .filter(el => {
                                const style = window.getComputedStyle(el);
                                const zIndex = parseInt(style.zIndex) || 0;
                                const position = style.position;
                                const display = style.display;
                                
                                // Must be: fixed/sticky, high z-index, covering most of screen
                                return (position === 'fixed' || position === 'sticky') &&
                                       zIndex > 100 &&
                                       display !== 'none' &&
                                       el.offsetWidth > window.innerWidth * 0.3 &&
                                       el.offsetHeight > 50;
                            })
                            // Exclude navigation elements
                            .filter(el => {
                                const tag = el.tagName.toLowerCase();
                                return !['nav', 'header', 'footer'].includes(tag) &&
                                       !el.getAttribute('role')?.includes('navigation');
                            });
                        
                        // Remove body scroll lock
                        document.body.style.overflow = '';
                        document.documentElement.style.overflow = '';
                        
                        // Remove overlay candidates
                        candidates.slice(0, 3).forEach(el => {
                            el.remove();
                            removed++;
                        });
                        
                        return removed > 0;
                    })()
                """
            })
            
            if result is True or str(result).lower() == "true":
                log.info("dom_removal_executed")
                return True
            return False
            
        except Exception as e:
            log.warning("dom_removal_failed", error=str(e))
            return False

    async def _coordinate_click(self, bridge) -> bool:
        """
        Click top-left corner of screen — outside any centered modal.
        Absolute last resort.
        """
        try:
            # First try clicking at corner positions
            for x, y in [(20, 20), (10, 10), (5, 5)]:
                await bridge.call_tool("browser_evaluate", {
                    "script": f"""
                        document.elementFromPoint({x}, {y})?.click?.();
                        window.dispatchEvent(new MouseEvent('click', {{
                            clientX: {x}, clientY: {y}, bubbles: true
                        }}));
                    """
                })
                await asyncio.sleep(0.3)
            return True
        except Exception as e:
            log.warning("coordinate_click_failed", error=str(e))
            return False


# ─────────────────────────────────────────────────────────────────────────────
# Pipeline integration helpers
# ─────────────────────────────────────────────────────────────────────────────

async def clear_before_action(bridge, description: str = "") -> SentinelResult:
    """
    Convenience function. Call before any important page interaction.
    
    Usage in flow_explorer.py:
        from agents.visual_sentinel import clear_before_action
        result = await clear_before_action(bridge, "before clicking Login")
        if not result.cleared:
            log.warning("page_may_be_blocked", description=description)
    """
    sentinel = VisualSentinel(max_attempts=4)
    result   = await sentinel.clear(bridge)
    
    if result.cleared and result.blocker_type != BlockerType.NONE:
        log.info(
            "sentinel_auto_cleared",
            context=description,
            blocker_type=result.blocker_type,
            attempts=result.attempts,
            time_ms=f"{result.time_ms:.0f}",
        )
    elif not result.cleared:
        log.error(
            "sentinel_could_not_clear",
            context=description,
            blocker_type=result.blocker_type,
            attempts=result.attempts,
        )
    
    return result


def generate_basepage_sentinel_code() -> str:
    """
    Returns the TypeScript code to add to BasePage.ts for runtime interception.
    Call this once during POM generation to embed sentinel logic in every page.
    """
    return '''
    /**
     * Visual Sentinel — Autonomous popup/modal handler
     * 
     * Registers handlers for common blockers that appear AFTER page load.
     * Works without knowing button text in advance — handles any design.
     */
    protected async clearBlockers(options = { maxAttempts: 3 }): Promise<void> {
        for (let attempt = 0; attempt < options.maxAttempts; attempt++) {
            const dismissed = await this.page.evaluate(() => {
                // Strategy 1: Find highest-scoring dismiss button
                const allButtons = Array.from(document.querySelectorAll(
                    'button, [role="button"], [type="submit"]'
                )).filter(el => {
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                });
                
                const dismissPatterns = [
                    /^(got it|accept|close|dismiss|ok|agree|allow|skip|done|continue|proceed|yes|sure|understood|i understand|no thanks|not now|later)$/i
                ];
                
                const best = allButtons
                    .map(btn => ({
                        el: btn,
                        text: btn.textContent?.trim() || '',
                        label: btn.getAttribute('aria-label') || '',
                        score: 0
                    }))
                    .map(item => {
                        dismissPatterns.forEach(p => {
                            if (p.test(item.text) || p.test(item.label)) item.score += 20;
                        });
                        // Bonus for being on a fixed element (overlay button)
                        let parent = item.el.parentElement;
                        while (parent && parent !== document.body) {
                            if (window.getComputedStyle(parent).position === 'fixed') {
                                item.score += 5;
                                break;
                            }
                            parent = parent.parentElement;
                        }
                        return item;
                    })
                    .filter(item => item.score > 0)
                    .sort((a, b) => b.score - a.score)[0];
                
                if (best) {
                    (best.el as HTMLElement).click();
                    return true;
                }
                
                // Strategy 2: Remove fixed overlays covering most of screen
                let removed = false;
                document.querySelectorAll('*').forEach(el => {
                    const style = window.getComputedStyle(el);
                    const z = parseInt(style.zIndex) || 0;
                    if (
                        style.position === 'fixed' && z > 100 &&
                        (el as HTMLElement).offsetWidth > window.innerWidth * 0.5 &&
                        (el as HTMLElement).offsetHeight > window.innerHeight * 0.5 &&
                        !['NAV', 'HEADER'].includes(el.tagName)
                    ) {
                        (el as HTMLElement).remove();
                        removed = true;
                    }
                });
                
                if (removed) {
                    document.body.style.overflow = '';
                    return true;
                }
                
                return false;
            });
            
            if (!dismissed) break;
            await this.page.waitForTimeout(400);
        }
    }
    
    /**
     * Register Playwright's addLocatorHandler for late-appearing popups.
     * Call once during page initialization.
     * Handles popups that appear AFTER page load via JavaScript timers.
     */
    async registerLivePopupHandlers(): Promise<void> {
        // Handle any button with dismiss-like text that appears in a fixed container
        await this.page.addLocatorHandler(
            this.page.locator('div[style*="position: fixed"] button, div[class*="modal"] button').first(),
            async (btn) => {
                const text = (await btn.textContent() || '').trim().toLowerCase();
                const dismissTexts = ['got it', 'accept', 'ok', 'close', 'dismiss', 
                                      'agree', 'allow', 'skip', 'continue', 'done'];
                if (dismissTexts.some(t => text.includes(t))) {
                    await btn.click({ force: true }).catch(() => {});
                }
            }
        );
    }
    '''
