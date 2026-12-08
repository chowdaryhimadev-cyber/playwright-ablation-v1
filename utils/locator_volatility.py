"""
utils/locator_volatility.py — Volatile Locator Classifier
===========================================================
Zero-LLM, deterministic classifier that separates structural locators
(nav links, form labels, action buttons) from content-volatile locators
(story titles, prices, usernames, live counters, timestamps).

Volatile locators are EXCLUDED from the stable_locators list passed to the
Surgeon — preventing the LLM from ever being tempted to write brittle tests
against content that changes within hours.

Inspired by: Meta Sapienz mutation testing patterns + Browser-Use/Stagehand
stable-reference classification.

Public API:
    classify_volatility(locators: list[dict]) -> tuple[list[dict], list[dict]]
    Returns: (structural_locators, volatile_locators)
"""

from __future__ import annotations

import re
from typing import Tuple

# ── Patterns that indicate content-volatile text ───────────────────────────
# These are evaluated against the locator's `name` field (accessible name).

_VOLATILE_PATTERNS: list[re.Pattern] = [
    # Prices and currency
    re.compile(r'^\$[\d,]+(\.\d{2})?$'),                          # $12.99
    re.compile(r'^[\d,]+(\.\d+)?\s*(USD|EUR|GBP|INR|BTC|ETH)$'), # 100 USD

    # Timestamps and dates
    re.compile(r'\b(ago|yesterday|today|just now|minute|hour|day|week|month|year)s?\b', re.I),
    re.compile(r'\b\d{1,2}[:\-]\d{2}(:\d{2})?\s*(AM|PM)?\b', re.I),         # 12:30 PM
    re.compile(r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b', re.I),

    # Counters and scores (3+ digits or "N points", "N comments")
    re.compile(r'^\d{3,}$'),                                        # raw numbers
    re.compile(r'\b\d+\s+(point|comment|vote|view|like|share|upvote|reply|repl)s?\b', re.I),

    # Usernames / handles
    re.compile(r'^@[a-zA-Z0-9_]+$'),                               # @username
    re.compile(r'^by\s+\w+$', re.I),                               # "by username"

    # Story/article titles (heuristic: > 30 chars AND mixed case AND no verb)
    # NOT applied here — too risky to false-positive on real nav labels.
    # Instead, handled via role-based logic below.

    # Live content keywords
    re.compile(r'\b(live|breaking|trending|sponsored|advertisement|ad)\b', re.I),
    re.compile(r'\b(score|rank|rating|stars?)\b.*\d', re.I),

    # Version strings
    re.compile(r'\bv?\d+\.\d+(\.\d+)?\b'),                         # v1.2.3

    # Dynamic IDs embedded in names
    re.compile(r'\b[a-f0-9]{8,}\b'),                                # hex tokens
    re.compile(r'\b[0-9a-zA-Z_\-]{20,}\b'),                        # long random strings
]

# ── Roles that are almost always structural regardless of name ─────────────
_ALWAYS_STRUCTURAL_ROLES = {
    "button", "textbox", "searchbox", "checkbox", "radio",
    "combobox", "menuitem", "tab", "switch", "option",
    "textbox", "dialog", "alertdialog"
}

# ── Nav link name patterns that are always structural ─────────────────────
_STRUCTURAL_NAV_PATTERNS: list[re.Pattern] = [
    re.compile(r'^(home|back|next|previous|more|load more|see all|sign in|log in|login|'
               r'logout|sign out|register|sign up|submit|save|cancel|close|open|expand|'
               r'collapse|menu|search|filter|sort|apply|reset|clear|confirm|continue|'
               r'proceed|accept|decline|agree|disagree|ok|yes|no|skip|skip all|'
               r'settings|profile|account|dashboard|help|support|about|contact|'
               r'privacy|terms|faq)$', re.I),
]

# ── Role+name combinations almost always volatile ─────────────────────────
_VOLATILE_ROLE_HEURISTICS = {
    "heading": lambda name: len(name) > 40,   # Long headings are usually article titles
    "link":    lambda name: len(name) > 80,   # Very long link names = article titles
    "text":    lambda _:    True,              # raw text nodes are always content
    "img":     lambda name: not name,          # unlabelled images are volatile
}


def _is_volatile(locator: dict) -> bool:
    """
    Returns True if the locator is classified as content-volatile.

    Decision tree (deterministic, zero LLM):
    1. If role is always-structural → NOT volatile
    2. If name matches a structural nav pattern → NOT volatile
    3. If name matches any volatile pattern → VOLATILE
    4. If role+name matches a volatile heuristic → VOLATILE
    5. Otherwise → NOT volatile (conservative default)
    """
    role = (locator.get("role") or "").lower().strip()
    name = (locator.get("name") or "").strip()
    testid = locator.get("testid") or ""

    # Rule 1: Roles that are always structural (form controls, interactive)
    if role in _ALWAYS_STRUCTURAL_ROLES:
        return False

    # Rule 2: If it has a data-testid, the dev explicitly marked it — structural
    if testid:
        return False

    # Rule 3: Nav-style link names that are always structural
    for pat in _STRUCTURAL_NAV_PATTERNS:
        if pat.match(name):
            return False

    # Rule 4: Content-volatile text patterns
    for pat in _VOLATILE_PATTERNS:
        if pat.search(name):
            return True

    # Rule 5: Role-based heuristics for content volatility
    if role in _VOLATILE_ROLE_HEURISTICS:
        if _VOLATILE_ROLE_HEURISTICS[role](name):
            return True

    return False


def classify_volatility(
    locators: list[dict],
) -> Tuple[list[dict], list[dict]]:
    """
    Classifies a list of locator dicts (from FlowExplorer) into:
      - structural_locators: safe to write tests against
      - volatile_locators: content-volatile, must not be used as test anchors

    Each volatile locator gets a `volatility_reason` field describing why it
    was classified as volatile (for audit/triage logging).

    Args:
        locators: list of locator dicts with keys: role, name, playwright, type, etc.

    Returns:
        (structural_locators, volatile_locators)
    """
    structural: list[dict] = []
    volatile: list[dict] = []

    for loc in locators:
        if _is_volatile(loc):
            enriched = dict(loc)
            role = (loc.get("role") or "").lower()
            name = (loc.get("name") or "")

            # Determine human-readable reason
            if role in _VOLATILE_ROLE_HEURISTICS and _VOLATILE_ROLE_HEURISTICS[role](name):
                reason = f"Long {role} text ({len(name)} chars) — likely article/story title"
            else:
                reason = "Name matches content-volatile pattern (price/timestamp/counter/username)"
            enriched["volatility_reason"] = reason
            volatile.append(enriched)
        else:
            structural.append(loc)

    return structural, volatile
