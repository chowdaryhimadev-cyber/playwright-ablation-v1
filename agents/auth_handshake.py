"""
agents/auth_handshake.py
========================
Automated "VIP Pass" Pre-Flight Authentication Handshake Engine.

Eliminates manual login and fragile UI typing by establishing authenticated
session storage state in the background before pipeline discovery and testing.

Architecture:
  1. Session Verifier: Fast, non-blocking check to verify if an existing storage
     state is genuinely authenticated (not just tracking cookies or empty state).
  2. Direct API Handshake: Optional explicit same-origin endpoint/payload mapping
     captures cookies or an explicitly mapped token; no guessed endpoint probes.
  3. Browser Handshake: Uses an isolated context, observed form controls,
     and standard cookie/localStorage state. Unsupported barriers fail explicitly.
  4. Enterprise Security: Zero hardcoded credentials; zero static app selectors;
     never logs secrets or tokens; 100% deterministic (0 LLM tokens).
"""

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urlparse, urljoin
from uuid import uuid4
from pydantic import BaseModel, ConfigDict, Field, model_validator

import structlog
from playwright.async_api import Page, async_playwright

from schemas import AuthHandshakeResult
from engine.run_workspace import artifact_path
from utils.naming import get_auth_state_path, get_domain_slug

log = structlog.get_logger(__name__)

class ApiLoginConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    endpoint: str = Field(min_length=1, max_length=4096)
    email_field: str = Field(min_length=1, max_length=128)
    password_field: str = Field(min_length=1, max_length=128)
    token_response_field: Optional[str] = Field(default=None, min_length=1, max_length=128)
    local_storage_key: Optional[str] = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def mapping_consistent(self):
        if self.email_field == self.password_field:
            raise ValueError("Credential fields must differ")
        if (self.token_response_field is None) != (self.local_storage_key is None):
            raise ValueError("Token response/storage mapping must be paired")
        return self

    def resolve_endpoint(self, base_url: str) -> str:
        if "\\" in self.endpoint or self.endpoint.startswith("//"):
            raise ValueError("Invalid API endpoint")
        target = urlparse(urljoin(base_url.rstrip("/") + "/", self.endpoint))
        base = urlparse(base_url)
        def origin(value):
            return value.scheme.lower(), value.hostname, value.port or (443 if value.scheme == "https" else 80)
        if (target.scheme not in ("http", "https") or target.username is not None
                or target.password is not None or target.fragment or origin(target) != origin(base)):
            raise ValueError("API endpoint must use target origin")
        return target.geturl()


class AuthHandshakeEngine:
    """Automated VIP Pass Authentication Engine for enterprise QA."""

    def __init__(
        self,
        base_url: str,
        target_route: str = "",
        auth_state_path: Optional[Path] = None,
        headless: bool = True,
    ):
        self.base_url = base_url.rstrip("/")
        self.target_route = target_route.strip("/")
        self.target_url = f"{self.base_url}/{self.target_route}" if self.target_route else self.base_url
        self.auth_state_path = auth_state_path or get_auth_state_path(self.base_url)
        self.headless = headless
        self.domain_slug = get_domain_slug(self.base_url)

    # ── Session Validation ───────────────────────────────────────────────────

    def has_cached_session_indicators(self) -> Tuple[bool, int, int]:
        """Return saved-state eligibility, never a claim of authentication.

        Names are application-defined; differential live access is authoritative.
        """
        try:
            if not self.auth_state_path.is_file():
                return False, 0, 0
            data = json.loads(self.auth_state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return False, 0, 0
            cookies = data.get("cookies", [])
            origins = data.get("origins", [])
            if not isinstance(cookies, list) or not isinstance(origins, list):
                return False, 0, 0
            def has_value(item):
                return (isinstance(item, dict) and isinstance(item.get("name"), str)
                        and bool(item["name"]) and isinstance(item.get("value"), str)
                        and bool(item["value"]))
            candidate = any(has_value(cookie) for cookie in cookies)
            for origin in origins:
                if not isinstance(origin, dict) or not isinstance(origin.get("localStorage", []), list):
                    return False, 0, 0
                candidate = candidate or any(has_value(item) for item in origin.get("localStorage", []))
            return candidate, len(cookies), len(origins)
        except Exception as exc:
            log.warning("auth_state_read_error", error_type=type(exc).__name__)
            return False, 0, 0

    async def verify_session_live(self, probe_target: str = "") -> bool:
        """
        Actively verifies if the saved session allows accessing protected views
        without presenting a password challenge, while an independent anonymous
        context is denied or challenged. This proves access discrimination, not role identity.
        """
        if not self.auth_state_path.exists():
            return False

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=self.headless)
                context = None
                anonymous = None
                try:
                    context = await browser.new_context(storage_state=str(self.auth_state_path))
                    page = await context.new_page()

                    probe_url = probe_target or self.target_url
                    log.info("auth_verify_probe_start", url=probe_url)

                    response = await page.goto(probe_url, wait_until="domcontentloaded", timeout=15000)
                    if response is None or not 200 <= response.status < 400:
                        log.warning("auth_verify_probe_http_failed", status=response.status if response else None)
                        return False
                    await asyncio.sleep(1.5)

                    current_url = page.url.lower()
                    parsed_current = urlparse(current_url)

                    # 1. Semantic DOM Inspection: Does the rendered DOM contain an active password challenge?
                    pw_locator = page.locator('input[type="password"]').first
                    has_password_box = await pw_locator.is_visible(timeout=3500)

                    parsed_target = urlparse(probe_url.lower())
                    same_origin = (parsed_current.scheme, parsed_current.netloc) == (parsed_target.scheme, parsed_target.netloc)
                    if not same_origin or has_password_box:
                        log.warning(
                            "auth_verify_probe_failed",
                            url=current_url,
                            password_box_visible=has_password_box,
                            same_origin=same_origin,
                        )
                        return False

                    anonymous = await browser.new_context()
                    anonymous_page = await anonymous.new_page()
                    anonymous_response = await anonymous_page.goto(
                        probe_url, wait_until="domcontentloaded", timeout=15000)
                    if anonymous_response is None:
                        return False
                    protected = anonymous_response.status in (401, 403)
                    if 200 <= anonymous_response.status < 400:
                        await asyncio.sleep(1.5)
                        protected = await anonymous_page.locator('input[type="password"]').first.is_visible(timeout=3500)
                    if not protected:
                        log.warning("auth_verify_no_access_discrimination")
                        return False
                    log.info("auth_verify_probe_success", qualification="DIFFERENTIAL_ACCESS_ONLY")
                    return True
                finally:
                    try:
                        try:
                            if anonymous is not None:
                                await anonymous.close()
                        finally:
                            if context is not None:
                                await context.close()
                    finally:
                        await browser.close()

        except Exception as e:
            log.warning("auth_verify_probe_exception", error_type=type(e).__name__)
            return False

    # ── Method 1: Direct Programmatic / API Handshake ─────────────────────────

    async def attempt_direct_api_login(self, email: str, password: str) -> Optional[AuthHandshakeResult]:
        """
        Attempts JSON authentication only with explicit same-origin endpoint/payload mapping.
        Captures session cookies directly with zero browser DOM overhead.
        """
        raw_config = os.getenv("AUTH_API_LOGIN_CONFIG")
        if not raw_config:
            log.info("auth_direct_api_not_configured")
            return None
        try:
            config = ApiLoginConfig.model_validate_json(raw_config)
            endpoint = config.resolve_endpoint(self.base_url)
        except Exception as exc:
            log.warning("auth_direct_api_config_invalid", error_type=type(exc).__name__)
            return None

        async with async_playwright() as p:
            request_context = await p.request.new_context()
            staged = None
            try:
                response = await request_context.post(
                    endpoint, data={config.email_field: email, config.password_field: password},
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    timeout=4000, max_redirects=0,
                )
                if response.status not in (200, 201):
                    return None
                state = await request_context.storage_state()
                if config.token_response_field is not None:
                    response_json = await response.json()
                    token = response_json.get(config.token_response_field) if isinstance(response_json, dict) else None
                    if not isinstance(token, str) or not token:
                        return None
                    parsed = urlparse(self.base_url)
                    state["origins"] = [{
                        "origin": f"{parsed.scheme}://{parsed.netloc}",
                        "localStorage": [{"name": config.local_storage_key, "value": token}],
                    }]
                self.auth_state_path.parent.mkdir(parents=True, exist_ok=True)
                staged = self.auth_state_path.with_name(f".{uuid4().hex}.tmp")
                staged.write_text(json.dumps(state), encoding="utf-8")
                staged.replace(self.auth_state_path)
                if not await self.verify_session_live():
                    return None
                _, cookie_count, origin_count = self.has_cached_session_indicators()
                return AuthHandshakeResult(
                    success=True, method="direct_api", session_path=str(self.auth_state_path),
                    cookie_count=cookie_count, origin_count=origin_count, authenticated_url=self.target_url,
                )
            except Exception as exc:
                log.warning("auth_direct_api_failed", error_type=type(exc).__name__)
                return None
            finally:
                try:
                    if staged is not None:
                        staged.unlink(missing_ok=True)
                finally:
                    await request_context.dispose()

    # ── Method 2: Stealth Headless Browser Handshake ─────────────────────────

    async def attempt_stealth_browser_login(self, email: str, password: str) -> AuthHandshakeResult:
        """
        Executes an automated background login using a stealth headless Chromium instance.
        Dispatches credentials into form controls, handles transitions, and captures storage state.
        """
        log.info("auth_stealth_browser_attempt_start", base_url=self.base_url, headless=self.headless)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=self.headless)
            context = None
            try:
                context = await browser.new_context(viewport={"width": 1280, "height": 800})
                page = await context.new_page()

                # 1. Navigate to target base_url
                await page.goto(self.base_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2.0)
                try:
                    frame = artifact_path("output/live_frame.png")
                    frame.parent.mkdir(parents=True, exist_ok=True)
                    await page.screenshot(path=str(frame))
                except Exception:
                    pass

                # 2. Check if login form is already visible, or find and click login trigger
                email_input = await self._find_visible_input(
                    page,
                    [
                        'input[type="email"]',
                        'input[name="email"]',
                        'input[name="username"]',
                        'input[name="identifier"]',
                        'input[placeholder*="email" i]',
                        'input[placeholder*="user" i]',
                        'input[autocomplete="email"]',
                        'input[autocomplete="username"]',
                    ],
                )

                if not email_input:
                    # Look for trigger button/link
                    log.info("auth_stealth_searching_trigger", base_url=self.base_url)
                    trigger_clicked = await self._find_and_click_auth_trigger(page)
                    if trigger_clicked:
                        await asyncio.sleep(2.0)
                        email_input = await self._find_visible_input(
                            page,
                            [
                                'input[type="email"]',
                                'input[name="email"]',
                                'input[name="username"]',
                                'input[placeholder*="email" i]',
                            ],
                        )

                if not email_input:
                    err_msg = (
                        f"Unable to detect email/username input form on '{self.base_url}'. "
                        "Ensure target is online or provide authenticated session state."
                    )
                    log.error("auth_stealth_no_input_found", error=err_msg)
                    return AuthHandshakeResult(
                        success=False,
                        method="failed",
                        session_path=str(self.auth_state_path),
                        error=err_msg,
                    )

                # 3. Enter Email
                log.info("auth_stealth_entering_email")
                await email_input.click()
                await email_input.fill(email)
                await asyncio.sleep(0.5)

                # 4. Check for Password field
                password_input = await self._find_visible_input(
                    page,
                    [
                        'input[type="password"]',
                        'input[name="password"]',
                        'input[placeholder*="password" i]',
                        'input[autocomplete="current-password"]',
                    ],
                )

                # Handle multi-step flows (e.g. email -> Next -> password)
                if not password_input:
                    log.info("auth_stealth_multi_step_advancing")
                    await email_input.press("Enter")
                    await asyncio.sleep(2.0)
                    password_input = await self._find_visible_input(
                        page,
                        ['input[type="password"]', 'input[name="password"]'],
                    )

                if not password_input:
                    err_msg = f"Password field not rendered on '{self.base_url}' after entering email."
                    log.error("auth_stealth_no_password_field", error=err_msg)
                    return AuthHandshakeResult(
                        success=False,
                        method="failed",
                        session_path=str(self.auth_state_path),
                        error=err_msg,
                    )

                # 5. Enter Password
                log.info("auth_stealth_entering_password")
                await password_input.click()
                await password_input.fill(password)
                await asyncio.sleep(0.5)

                # 6. Submit Login Form
                log.info("auth_stealth_submitting_form")
                submitted = await self._find_and_click_submit(page)
                if not submitted:
                    await password_input.press("Enter")

                # 7. Wait for auth state settling (URL change or network quiet)
                log.info("auth_stealth_waiting_settle")
                try:
                    await page.wait_for_url(
                        lambda u: not any(x in u.lower() for x in ["/login", "/signin", "/auth"]),
                        timeout=15000,
                    )
                except Exception:
                    pass

                await asyncio.sleep(5.0)

                # 8. Save actual browser authentication state
                self.auth_state_path.parent.mkdir(parents=True, exist_ok=True)
                
                await context.storage_state(path=str(self.auth_state_path))


                current_url = page.url

                # 9. Verify the session
                is_valid = await self.verify_session_live()
                has_tok, c_count, o_count = self.has_cached_session_indicators()

                if is_valid:
                    log.info(
                        "auth_stealth_success",
                        session_path=str(self.auth_state_path),
                        cookies=c_count,
                        origins=o_count,
                    )
                    return AuthHandshakeResult(
                        success=True,
                        method="stealth_browser",
                        session_path=str(self.auth_state_path),
                        cookie_count=c_count,
                        origin_count=o_count,
                        authenticated_url=current_url,
                    )
                else:
                    err_msg = f"Auth submitted but valid session state could not be verified on '{self.base_url}'."
                    log.warning("auth_stealth_unverified", error=err_msg)
                    return AuthHandshakeResult(
                        success=False,
                        method="failed",
                        session_path=str(self.auth_state_path),
                        error=err_msg,
                    )

            except Exception as e:
                log.error("auth_stealth_exception", error_type=type(e).__name__)
                return AuthHandshakeResult(
                    success=False,
                    method="failed",
                    session_path=str(self.auth_state_path),
                    error="Browser login failed: " + type(e).__name__,
                )
            finally:
                try:
                    if context is not None:
                        await context.close()
                finally:
                    await browser.close()

    async def _find_visible_input(self, page: Page, selectors: List[str]):
        """Finds first visible input matching any of the semantic selector patterns."""
        for sel in selectors:
            try:
                elements = await page.locator(sel).all()
                for el in elements:
                    if await el.is_visible():
                        return el
            except Exception:
                continue
        return None

    async def _find_and_click_auth_trigger(self, page: Page) -> bool:
        """Finds and clicks standard login/sign-in trigger links or buttons."""
        trigger_script = """
        () => {
            const TRIGGERS = ['log in', 'login', 'sign in', 'signin'];
            const elements = Array.from(document.querySelectorAll('button, a, [role="button"]'));
            for (const el of elements) {
                const isVisible = el.offsetParent !== null || (el.offsetWidth > 0 && el.offsetHeight > 0);
                if (!isVisible || el.disabled) continue;
                const text = (el.innerText || el.textContent || '').trim().toLowerCase();
                if (TRIGGERS.some(t => text === t || (text.length < 20 && text.includes(t)))) {
                    el.click();
                    return true;
                }
            }
            return false;
        }
        """
        try:
            res = await page.evaluate(trigger_script)
            return bool(res)
        except Exception:
            return False

    async def _find_and_click_submit(self, page: Page) -> bool:
        """Finds and clicks standard form submit buttons, prioritizing text heuristics over blind type='submit'."""
        submit_script = """
        () => {
            const SUBMITS = ['log in', 'login', 'sign in', 'signin', 'continue', 'submit'];
            const buttons = Array.from(document.querySelectorAll('button, input[type="submit"]'));
            const visible = buttons.filter(b => b.offsetParent !== null || (b.offsetWidth > 0 && b.offsetHeight > 0));
            
            // 1. First look for text match
            for (const b of visible) {
                if (b.disabled) continue;
                const text = (b.innerText || b.value || b.textContent || '').trim().toLowerCase();
                if (SUBMITS.some(s => text === s || text.startsWith(s))) {
                    b.click();
                    return true;
                }
            }
            // 2. Fallback to type=submit
            for (const b of visible) {
                if (b.disabled) continue;
                if (b.type === 'submit') {
                    b.click();
                    return true;
                }
            }
            return false;
        }
        """
        try:
            res = await page.evaluate(submit_script)
            return bool(res)
        except Exception:
            return False

    # ── Orchestrated Main Handshake Entrypoint ────────────────────────────────

    async def execute_handshake(
        self,
        email: Optional[str] = None,
        password: Optional[str] = None,
        force_refresh: bool = False,
    ) -> AuthHandshakeResult:
        """
        Orchestrates full automated authentication:
          1. Validates existing session cache (unless force_refresh is True).
          2. Attempts direct API login.
          3. Attempts stealth background browser login.
          4. Records structured failure if unresolved.
        """
        # Step 1: Check existing cache
        if not force_refresh:
            has_tokens, c_count, o_count = self.has_cached_session_indicators()
            if has_tokens:
                is_valid = await self.verify_session_live()
                if is_valid:
                    log.info(
                        "auth_handshake_cache_valid",
                        domain=self.domain_slug,
                        path=str(self.auth_state_path),
                    )
                    return AuthHandshakeResult(
                        success=True,
                        method="cached_valid",
                        session_path=str(self.auth_state_path),
                        cookie_count=c_count,
                        origin_count=o_count,
                        authenticated_url=self.target_url,
                    )
                else:
                    log.warning(
                        "auth_handshake_cache_expired_or_invalid",
                        domain=self.domain_slug,
                        msg="Cached session state failed live verification. Refreshing credentials.",
                    )

        # Retrieve credentials
        resolved_email = email or os.getenv("TEST_EMAIL")
        resolved_password = password or os.getenv("TEST_PASSWORD")

        if not resolved_email or not resolved_password:
            err_msg = (
                f"Authentication required for '{self.base_url}', but TEST_EMAIL and "
                "TEST_PASSWORD are not configured in environment or Vault."
            )
            log.warning("auth_handshake_missing_credentials", error=err_msg)
            return AuthHandshakeResult(
                success=False,
                method="failed",
                session_path=str(self.auth_state_path),
                error=err_msg,
            )

        # Step 2: Attempt direct API login
        api_result = await self.attempt_direct_api_login(resolved_email, resolved_password)
        if api_result and api_result.success:
            return api_result

        # Step 3: Attempt stealth browser login
        browser_result = await self.attempt_stealth_browser_login(resolved_email, resolved_password)
        if browser_result.success:
            return browser_result

        # Step 4: Record triage incident
        self._record_auth_failure_triage(browser_result.error or "Auth handshake failed")
        return browser_result

    def _record_auth_failure_triage(self, error_message: str) -> None:
        """Persists triage record per Protocol v5 Section 7."""
        triage_dir = Path("output/triage")
        triage_dir.mkdir(parents=True, exist_ok=True)
        triage_file = triage_dir / f"auth_failure_{self.domain_slug}_{int(datetime.now().timestamp())}.json"
        payload = {
            "target_url": self.base_url,
            "domain_slug": self.domain_slug,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "category": "AuthenticationError",
            "error": error_message,
            "remediation": "Check TEST_EMAIL / TEST_PASSWORD or capture session via scripts/auth_capture.py",
        }
        try:
            triage_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            log.info("auth_triage_logged", path=str(triage_file))
        except Exception as e:
            log.warning("auth_triage_write_failed", error=str(e))
