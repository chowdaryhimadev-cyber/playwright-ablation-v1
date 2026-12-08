"""Bounded live discovery with run-owned sessions and observed same-origin links."""

import asyncio
from contextvars import copy_context
from urllib.parse import urljoin, urlparse
from pathlib import Path

from logger import StructuredLogger

log = StructuredLogger("SiteCrawler")

_SKIP_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".svg", ".ico",
                    ".pdf", ".zip", ".css", ".js", ".woff", ".woff2"}


def _origin(url: str) -> tuple:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Discovery requires an HTTP(S) URL without credentials")
    return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


def _extract_links_from_elements(elements: list, base_url: str, base_domain: str) -> list[str]:
    links = []
    seen = set()
    for el in elements:
        href = el.get("href", "")
        if not isinstance(href, str) or not href.strip():
            continue
        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)
        canonical = full_url
        if canonical in seen:
            continue
        try:
            same_origin = _origin(full_url) == _origin(base_url)
        except ValueError:
            same_origin = False
        if same_origin and not any(parsed.path.lower().endswith(ext) for ext in _SKIP_EXTENSIONS):
            seen.add(canonical)
            links.append(canonical)
    return links


def _crawl_with_session(base_url: str, max_pages: int, use_auth: bool = True) -> str:
    """Reuse one isolated context; authentication is handled before discovery."""
    import os
    from playwright.sync_api import sync_playwright
    from agents.live_browser_tool import (
        _DOM_EXTRACTOR_JS,
        _format_elements,
    )

    from engine.run_workspace import current_workspace
    from utils.naming import get_auth_state_path
    origin = _origin(base_url)
    owner = current_workspace()
    auth_path = None
    if use_auth:
        if owner is not None:
            auth_path = owner.owned(get_auth_state_path(owner.target_url))
        else:
            explicit = os.getenv("AUTH_STATE_PATH")
            auth_path = Path(explicit) if explicit else get_auth_state_path(base_url)
    base_domain = urlparse(base_url).netloc
    visited: set[str] = set()
    to_visit: list[str] = [base_url]
    site_map_parts: list[str] = []

    with sync_playwright() as p:
        is_headless = os.getenv("HEADED") != "1" and os.getenv("PLAYWRIGHT_HEADED") != "1"
        browser = p.chromium.launch(headless=is_headless)
        ctx = None
        try:
            options = {"viewport": {"width": 1280, "height": 720}}
            if auth_path is not None and auth_path.is_file():
                options["storage_state"] = str(auth_path)
            ctx = browser.new_context(**options)
            page = ctx.new_page()
            while to_visit and len(visited) < max_pages:
                url = to_visit.pop(0)
                if url in visited:
                    continue
                visited.add(url)
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                    if response is None or not 200 <= response.status < 400 or _origin(page.url) != origin:
                        log.warning("crawl_document_unavailable", status=response.status if response else None)
                        continue
                    title = page.title()
                    elements = page.evaluate(_DOM_EXTRACTOR_JS)
                    for link in _extract_links_from_elements(elements, page.url, base_domain):
                        if link not in visited and link not in to_visit:
                            to_visit.append(link)
                    tree = _format_elements(page.url, title, elements)
                    # Interactive controls alone omit read-only state needed to
                    # ground requested assertions (summaries, balances, status).
                    visible_text = page.evaluate("() => document.body ? document.body.innerText : ''")
                    if not isinstance(visible_text, str):
                        visible_text = ""
                    site_map_parts.append(f"\n\n--- PAGE: {page.url} ---\n{tree}\nOBSERVED VISIBLE TEXT:\n{visible_text[:10000]}")
                except Exception as exc:
                    log.warning("crawl_failed", error=type(exc).__name__)
        finally:
            try:
                if ctx is not None:
                    ctx.close()
            finally:
                browser.close()

    return "".join(site_map_parts)


async def build_live_site_map(base_url: str, max_pages: int = 5, use_auth: bool = True) -> str:
    """
    Async entry point. Runs the synchronous session-persistent crawler
    in a thread executor so it doesn't block the asyncio event loop.
    """
    if type(use_auth) is not bool or type(max_pages) is not int or max_pages <= 0:
        raise ValueError("use_auth must be boolean and max_pages a positive integer")
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None, copy_context().run, _crawl_with_session, base_url, max_pages, use_auth
        )
        log.success("site_crawler_finished", pages_scraped=result.count("--- PAGE:"))
        return result
    except Exception as e:
        log.error("site_crawler_fatal", error=type(e).__name__)
        return ""
