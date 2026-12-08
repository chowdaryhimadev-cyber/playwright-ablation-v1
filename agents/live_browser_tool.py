"""
agents/live_browser_tool.py  [v5 — explicit auth-intent fix]
================================================================
THE CATCH-22 FIX:
  Previous versions auto-logged in whenever a redirect-to-login was
  detected, with no way to distinguish "I got redirected while trying
  to scrape a PROTECTED page" from "I am deliberately scraping the
  LOGIN page itself." This made it impossible to ever see the actual
  login form/modal — the crawler always jumped straight past it.

  FIX: get_accessibility_tree() now accepts an explicit `skip_auto_login`
  flag. The CALLER (Surgeon) knows which module it's generating tests
  for and sets this flag whenever the target module IS a public
  auth-related route (login, signup, forgot-password, etc).
  Auto-login only fires when scraping a PROTECTED page and skip_auto_login
  is False — never when we're intentionally looking at the login UI itself.

ALSO INCLUDED (from prior fixes):
  - domcontentloaded + 2s render wait (not networkidle)
  - data-test/data-testid/data-cy extraction
  - Multi-step interaction capture (click through overlays/modals)
  - Cross-origin iframe detection (Razorpay/Stripe/etc — flagged as
    NOT AUTOMATABLE)
  - 8000 char output cap
"""

from __future__ import annotations
import os
import re
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

MAX_OUTPUT_CHARS = 8_000

_TEST_CREDS = [
    (os.getenv("TEST_USERNAME", "standard_user"),
     os.getenv("TEST_PASSWORD", "secret_sauce")),
]

# Public auth-related routes — auto-login must NEVER fire when these
# are the explicit scrape target. Surgeon checks module path against
# this list and passes skip_auto_login=True accordingly.
PUBLIC_AUTH_PATTERNS = [
    "/login", "/signin", "/sign-in", "/signup", "/sign-up",
    "/register", "/forgot-password", "/reset-password",
]

_UNAUTOMATABLE_IFRAMES = [
    "razorpay", "stripe", "paypal", "braintree", "square",
    "recaptcha", "hcaptcha", "cloudflare", "jumio", "onfido",
]

_DOM_EXTRACTOR_JS = """
() => {
  const seen = new WeakSet(), result = [];
  const SELS = [
    'button','a[href]','input','select','textarea',
    '[role="button"]','[role="checkbox"]','[role="radio"]',
    '[role="combobox"]','[role="tab"]','[role="menuitem"]',
    '[role="link"]','[role="textbox"]','[role="switch"]',
    '[role="searchbox"]','label','h1','h2','h3',
    '[data-test]','[data-testid]','[data-cy]','[aria-label]'
  ];
  SELS.forEach(sel => {
    try {
      document.querySelectorAll(sel).forEach(el => {
        if (seen.has(el)) return;
        seen.add(el);
        const s = window.getComputedStyle(el);
        if (s.display==='none'||s.visibility==='hidden') return;
        const r = el.getBoundingClientRect();
        if (r.width===0&&r.height===0) return;
        result.push({
          tag:        el.tagName.toLowerCase(),
          type:       el.type||'',
          role:       el.getAttribute('role')||el.tagName.toLowerCase(),
          id:         el.id||'',
          name:       el.getAttribute('name')||'',
          ariaLabel:  el.getAttribute('aria-label')||'',
          placeholder:el.getAttribute('placeholder')||'',
          text:       (el.innerText||el.textContent||'').trim().slice(0,80),
          dataTest:   el.getAttribute('data-test')||'',
          dataTestId: el.getAttribute('data-testid')||'',
          dataCy:     el.getAttribute('data-cy')||'',
        });
      });
    } catch(e) {}
  });
  return result;
}
"""

_IFRAME_CHECK_JS = """
() => Array.from(document.querySelectorAll('iframe')).map(f => ({
  src: f.src||'', title: f.title||'', name: f.name||''
}))
"""


def _is_public_auth_route(module: str) -> bool:
    """True if this module IS a login/signup/etc page — never auto-login here."""
    return any(p in module.lower() for p in PUBLIC_AUTH_PATTERNS)


def _goto(page, url: str) -> None:
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    except PWTimeout:
        pass
    page.wait_for_timeout(2_000)


def _was_redirected(page, target: str) -> bool:
    def _norm(u: str) -> str:
        u = (u or "").lower().rstrip("/")
        return re.sub(r'^https?://(?:www\.)?', '', u)

    if _norm(page.url) == _norm(target):
        return False
    try:
        return page.locator('input[type="password"]').count() > 0
    except Exception:
        return False



def _dismiss_overlays(page) -> None:
    """
    Best-effort dismissal of promo overlays / cookie banners that block
    the login form. Tries common close-button patterns; failures are
    silently ignored since not every site has one.
    """
    close_selectors = [
        '[aria-label="Close"]', '[aria-label="close"]',
        'button:has-text("×")', 'button:has-text("✕")',
        'button:has-text("Dismiss")', 'button:has-text("No thanks")',
        'button:has-text("Maybe later")', '.modal-close', '.close-button',
    ]
    for sel in close_selectors:
        try:
            btn = page.locator(sel).first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=2_000)
                page.wait_for_timeout(500)
        except Exception:
            continue


def _open_login_form_if_needed(page) -> None:
    """
    Some sites hide the login form behind a navbar 'Log in' button that
    opens a modal, rather than showing the form directly on /login.
    Best-effort: click common 'login trigger' buttons if a password
    field isn't already visible.
    """
    try:
        if page.locator('input[type="password"]').count() > 0:
            return  # form already visible
    except Exception:
        pass

    trigger_selectors = [
        'button:has-text("Log in")', 'button:has-text("Login")',
        'button:has-text("Sign in")', 'a:has-text("Log in")',
        'a:has-text("Sign in")', '[data-test="login-button"]',
        'nav button:has-text("Login")',
    ]
    for sel in trigger_selectors:
        try:
            btn = page.locator(sel).first
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=2_000)
                page.wait_for_timeout(1_000)
                if page.locator('input[type="password"]').count() > 0:
                    return
        except Exception:
            continue


def _try_login(page, target: str) -> bool:
    for user, pwd in _TEST_CREDS:
        if not user or not pwd:
            continue
        try:
            _dismiss_overlays(page)
            _open_login_form_if_needed(page)

            pf = page.locator('input[type="password"]').first
            if pf.count() == 0:
                continue
            for sel in ['input[type="text"]', 'input[name="user-name"]',
                        'input[name="username"]', 'input[name="email"]',
                        'input[type="email"]', 'input[id*="user"]',
                        'input[placeholder*="user" i]', 'input[placeholder*="email" i]']:
                try:
                    u = page.locator(sel).first
                    if u.count() > 0:
                        u.fill(user)
                        break
                except Exception:
                    continue
            pf.fill(pwd)
            for btn in ['button[type="submit"]', 'input[type="submit"]',
                        '[data-test="login-button"]', 'button:has-text("Login")',
                        'button:has-text("Log in")', 'button:has-text("Sign in")']:
                try:
                    b = page.locator(btn).first
                    if b.count() > 0:
                        b.click()
                        break
                except Exception:
                    continue
            page.wait_for_timeout(2_000)
            _goto(page, target)
            if not _was_redirected(page, target):
                return True
        except Exception:
            continue
    return False


def _detect_unautomatable_iframes(page) -> list[str]:
    try:
        iframes = page.evaluate(_IFRAME_CHECK_JS)
        found = []
        for f in iframes:
            src = (f.get("src", "") + f.get("title", "")).lower()
            for provider in _UNAUTOMATABLE_IFRAMES:
                if provider in src and provider not in found:
                    found.append(provider)
        return found
    except Exception:
        return []


def _format_elements(url: str, title: str, elements: list,
                     step_label: str = "PAGE LOAD",
                     unautomatable: list | None = None) -> str:
    lines = [f"=== PAGE: {title} ===", f"=== URL : {url} ===",
             f"=== CAPTURED AT: {step_label} ===", ""]

    if unautomatable:
        lines.append("⚠️  THIRD-PARTY IFRAMES (cross-origin — CANNOT be automated):")
        for p in unautomatable:
            lines.append(f"   - {p.upper()}: requires API-level testing, not browser automation")
        lines.append("   Skip any test requirements interacting with these iframes.")
        lines.append("")

    dt_els = [e for e in elements if e.get("dataTest") or e.get("dataTestId") or e.get("dataCy")]
    if dt_els:
        lines.append("SECTION 1 — DATA-TEST ATTRIBUTES (most stable):")
        lines.append("Syntax: page.locator('[data-test=\"value\"]')")
        lines.append("─" * 50)
        for e in dt_els:
            attrs = []
            if e.get("dataTest"):   attrs.append(f'data-test="{e["dataTest"]}"')
            if e.get("dataTestId"): attrs.append(f'data-testid="{e["dataTestId"]}"')
            if e.get("dataCy"):     attrs.append(f'data-cy="{e["dataCy"]}"')
            label = e.get("text") or e.get("ariaLabel") or e.get("placeholder") or ""
            lines.append(f"  [{e['tag']}] {' | '.join(attrs)}  ({label[:50]})")
        lines.append("")

    lines.append("SECTION 2 — ARIA ROLES (getByRole fallback):")
    lines.append("─" * 50)
    seen = set()
    for e in elements:
        role  = e.get("role") or e.get("tag")
        label = e.get("ariaLabel") or e.get("text") or e.get("placeholder") or ""
        key   = f"{role}:{label}"
        if key in seen or not label.strip():
            continue
        seen.add(key)
        lines.append(f'  getByRole("{role}", {{name: "{label[:50]}"}}) ')
    lines.append("")

    lines.append("SECTION 3 — LABELS & PLACEHOLDERS:")
    lines.append("─" * 50)
    for e in elements:
        if e.get("placeholder"): lines.append(f'  getByPlaceholder("{e["placeholder"][:60]}")')
        if e.get("ariaLabel"):   lines.append(f'  getByLabel("{e["ariaLabel"][:60]}")')

    result = "\n".join(lines)
    if len(result) > MAX_OUTPUT_CHARS:
        result = result[:MAX_OUTPUT_CHARS] + "\n... [truncated]"
    return result


def get_accessibility_tree(
    url: str,
    interaction_steps: list[dict] | None = None,
    skip_auto_login: bool = False,
    module: str | None = None,
) -> str:
    """
    Navigate to url and return a structured element description.

    Args:
      interaction_steps: optional actions to reveal dynamic content
        e.g. [{"action": "click", "selector": "button:has-text('Buy')"}]
      skip_auto_login: if True, NEVER attempt auto-login even if a
        password field or redirect-to-login is detected. Set this to
        True whenever the module being scraped IS the login/signup
        page itself — otherwise the crawler will always jump past
        the very form you're trying to test.
      module: optional module path — if provided and it matches a
        public auth pattern (/login, /signup, etc), skip_auto_login
        is automatically forced True regardless of the explicit flag,
        as a safety net against the caller forgetting to set it.

    THE CATCH-22 FIX: without this parameter, every scrape of a login
    page would immediately log in and capture the POST-login dashboard,
    making it structurally impossible to ever see the login form.
    """
    # Safety net: auto-detect public auth routes even if caller forgot
    if module and _is_public_auth_route(module):
        skip_auto_login = True

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx     = browser.new_context(
                viewport   = {"width": 1280, "height": 720},
                user_agent = (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
                ),
            )
            page = ctx.new_page()
            _goto(page, url)

            # Always try to dismiss overlays — these block visibility checks
            # regardless of auth intent (promo banners, cookie notices)
            _dismiss_overlays(page)

            if skip_auto_login:
                # Explicitly scraping the login page itself — make SURE
                # the login form is open/visible, but NEVER submit it.
                _open_login_form_if_needed(page)
            elif _was_redirected(page, url):
                # Got bounced to login while trying to reach a PROTECTED
                # page — auto-login is appropriate here.
                ok = _try_login(page, url)
                if not ok:
                    title    = page.title()
                    elements = page.evaluate(_DOM_EXTRACTOR_JS)
                    browser.close()
                    return (
                        f"[WARNING: Auth redirect for {url} — login failed. "
                        f"Showing login page elements.]\n\n"
                        + _format_elements(url, title, elements)
                    )

            step_label = "PAGE LOAD"
            if interaction_steps:
                for step in interaction_steps:
                    action, selector, value = (
                        step.get("action", ""), step.get("selector", ""), step.get("value", "")
                    )
                    try:
                        if action == "click":
                            page.locator(selector).first.click()
                            page.wait_for_timeout(1_500)
                            step_label = f"AFTER CLICK: {selector[:40]}"
                        elif action == "fill":
                            page.locator(selector).first.fill(value)
                            step_label = f"AFTER FILL: {selector[:40]}"
                        elif action == "wait":
                            page.wait_for_timeout(int(value or 2000))
                    except Exception as e:
                        step_label += f" [step failed: {e}]"

            title         = page.title()
            elements      = page.evaluate(_DOM_EXTRACTOR_JS)
            unautomatable = _detect_unautomatable_iframes(page)

            # ── Vision fallback gate ───────────────────────────────────────
            # Only fires when DOM extraction genuinely cannot label enough
            # elements. This is the cost-bounded trigger — NOT a default.
            vision_block = ""
            try:
                from agents.som_vision import should_use_vision, capture_annotated_screenshot
                use_vision, confidence = should_use_vision(elements)
                if use_vision:
                    slug = (module or url).strip("/").replace("/", "_") or "page"
                    print(f"[Vision Fallback] Label confidence {confidence:.0%} "
                          f"below threshold for {url} — using Set-of-Mark")
                    som_result = capture_annotated_screenshot(page, slug)
                    if som_result:
                        vision_block = (
                            f"\n\n=== VISION FALLBACK ACTIVE (confidence: {confidence:.0%}) ===\n"
                            f"Many elements on this page have no text/label/data-test.\n"
                            f"An annotated screenshot was captured: {som_result['screenshot_path']}\n"
                            f"Numbered element map ({len(som_result['element_map'])} elements):\n"
                            + "\n".join(
                                f"  [{i}] {info['tag']} role={info['role']} "
                                f"text=\"{info['text'][:40]}\""
                                for i, info in list(som_result['element_map'].items())[:30]
                            )
                            + "\nTo target an unlabeled element, use: "
                              "page.locator('[data-ai-marker=\"ai-marker-N\"]')\n"
                              "ONLY use this for elements with NO other identifiable "
                              "text/role/data-test in the sections above.\n"
                        )
            except ImportError:
                pass  # som_vision module not present — DOM-only is fine
            except Exception as exc:
                print(f"[Vision Fallback] Skipped due to error: {exc}")

            browser.close()

        return _format_elements(url, title, elements, step_label, unautomatable) + vision_block

    except Exception as exc:
        return f"[BrowserError: {exc}]"


def detect_page_complexity(url: str) -> dict:
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page    = browser.new_page()
            _goto(page, url)
            iframes = _detect_unautomatable_iframes(page)
            is_spa = page.evaluate("""() => !!(
                window.__REACT_FIBER_TYPES__ || window.next || window.nuxt ||
                window.angular || window.Vue ||
                document.querySelector('#__next') || document.querySelector('#app')
            )""")
            browser.close()
        skip = bool(iframes)
        reason = (f"Contains cross-origin iframes ({', '.join(iframes)}) "
                  f"that cannot be automated by any browser tool."
                  if iframes else "No unautomatable content detected.")
        return {"has_unautomatable_iframes": bool(iframes), "iframe_providers": iframes,
                "is_spa": is_spa, "skip_healing": skip, "reason": reason}
    except Exception as exc:
        return {"has_unautomatable_iframes": False, "iframe_providers": [],
                "is_spa": False, "skip_healing": False, "reason": f"Could not check: {exc}"}


def validate_selector_live(selector: str, url: str) -> str:
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page    = browser.new_page()
            _goto(page, url)
            count = page.locator(selector).count()
            browser.close()
        if count == 0: return f"FAIL: '{selector}' not found."
        if count > 1:  return f"WARNING: '{selector}' matched {count} elements."
        return f"OK: '{selector}' — 1 element."
    except Exception as exc:
        return f"[BrowserError: {exc}]"


def take_snapshot(url: str, output_path: str) -> bool:
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page    = browser.new_page()
            _goto(page, url)
            page.screenshot(path=output_path, full_page=True)
            browser.close()
        return True
    except Exception as exc:
        print(f"[Snapshot failed] {exc}")
        return False

def check_url_accessible(url: str, use_auth: bool = True) -> dict:
    """Probe HTTP availability using only the active run's session when scoped."""
    import os
    from pathlib import Path
    from utils.naming import get_auth_state_path
    from engine.run_workspace import current_workspace
    try:
        owner = current_workspace()
        if not use_auth:
            auth_path = None
        elif owner is not None:
            auth_path = owner.owned(get_auth_state_path(owner.target_url))
        else:
            auth_env = os.getenv("AUTH_STATE_PATH")
            auth_path = Path(auth_env) if auth_env else get_auth_state_path(url)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = None
            try:
                context = (browser.new_context(storage_state=str(auth_path))
                           if auth_path is not None and auth_path.is_file() else browser.new_context())
                page = context.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=15000)
                ok = resp is not None and 200 <= resp.status < 400
                count = page.locator("button, a, input, select").count()
                title = page.title() if ok else ""
                text = ""
                if ok:
                    text = (page.evaluate("document.body.innerText") or "")[:1000]
                return {
                    "accessible": ok, "element_count": count,
                    "reason": "OK" if ok else f"HTTP {resp.status}" if resp else "Failed to load",
                    "title": title, "text": text,
                }
            finally:
                try:
                    if context is not None:
                        context.close()
                finally:
                    browser.close()
    except Exception as exc:
        return {"accessible": False, "element_count": 0, "reason": type(exc).__name__, "title": "", "text": ""}
