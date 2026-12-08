"""
engine/zero_token_healer.py - Zero-Token Tree-Distance Healer
===========================================================
Clean-Room Implementation of local mathematical DOM tree-diffing and locator healing.
Calculates Levenshtein/LCS edit distances across Accessibility Tree (AX) nodes to heal
broken Playwright locators without making LLM API calls ($0.00 cost, 0 tokens).
"""

from __future__ import annotations
import re
from typing import Dict, List, Optional, Tuple
from pydantic import BaseModel


def levenshtein_similarity(s1: str, s2: str) -> float:
    """Computes normalized Levenshtein similarity in range [0.0, 1.0]."""
    s1, s2 = s1.strip().lower(), s2.strip().lower()
    if not s1 and not s2:
        return 1.0
    if not s1 or not s2:
        return 0.0
    if s1 == s2:
        return 1.0

    len1, len2 = len(s1), len(s2)
    # Dynamic programming distance matrix
    matrix = [[0] * (len2 + 1) for _ in range(len1 + 1)]
    for i in range(len1 + 1):
        matrix[i][0] = i
    for j in range(len2 + 1):
        matrix[0][j] = j

    for i in range(1, len1 + 1):
        for j in range(1, len2 + 1):
            cost = 0 if s1[i - 1] == s2[j - 1] else 1
            matrix[i][j] = min(
                matrix[i - 1][j] + 1,       # deletion
                matrix[i][j - 1] + 1,       # insertion
                matrix[i - 1][j - 1] + cost # substitution
            )

    dist = matrix[len1][len2]
    max_len = max(len1, len2)
    return max(0.0, 1.0 - (dist / max_len))


def lcs_similarity(s1: str, s2: str) -> float:
    """Computes normalized Longest Common Subsequence (LCS) similarity."""
    s1, s2 = s1.strip().lower(), s2.strip().lower()
    if not s1 or not s2:
        return 0.0
    if s1 in s2 or s2 in s1:
        return min(len(s1), len(s2)) / max(len(s1), len(s2))

    len1, len2 = len(s1), len(s2)
    dp = [[0] * (len2 + 1) for _ in range(len1 + 1)]
    for i in range(len1):
        for j in range(len2):
            if s1[i] == s2[j]:
                dp[i + 1][j + 1] = dp[i][j] + 1
            else:
                dp[i + 1][j + 1] = max(dp[i + 1][j], dp[i][j + 1])

    lcs_len = dp[len1][len2]
    return (2.0 * lcs_len) / (len1 + len2)


class HealedCandidate(BaseModel):
    original_locator: str
    healed_locator: str
    role: str
    original_name: str
    matched_name: str
    confidence_score: float
    token_cost: float = 0.00


class ZeroTokenHealer:
    """
    Deterministic mathematical locator repair engine.
    Finds best matching DOM element from observed accessibility snapshot.
    """

    def __init__(self, confidence_threshold: float = 0.70):
        self.confidence_threshold = confidence_threshold

    def parse_locator(self, locator_str: str) -> Tuple[str, str]:
        """
        Extracts (role, name) from Playwright locator string.
        Examples:
          page.getByRole('button', { name: 'Search' }) -> ('button', 'Search')
          page.getByText('Products found') -> ('text', 'Products found')
        """
        role_match = re.search(r"getByRole\(\s*['\"]([^'\"]+)['\"]\s*,\s*\{\s*name:\s*['\"]([^'\"]+)['\"]", locator_str)
        if role_match:
            return role_match.group(1).lower(), role_match.group(2)

        text_match = re.search(r"getByText\(\s*['\"]([^'\"]+)['\"]", locator_str)
        if text_match:
            return "text", text_match.group(1)

        regex_match = re.search(r"getByText\(\s*/([^/]+)/", locator_str)
        if regex_match:
            return "text", regex_match.group(1)

        return "", ""

    def heal(
        self,
        broken_locator: str,
        observed_nodes: List[Dict[str, str]]
    ) -> Optional[HealedCandidate]:
        """
        Attempts zero-token healing of a broken locator against a list of live observed nodes.
        Each node is expected to have keys: 'role', 'name' (and optionally 'ref', 'type').
        """
        target_role, target_name = self.parse_locator(broken_locator)
        if not target_name:
            return None

        best_node = None
        best_score = 0.0

        for node in observed_nodes:
            node_role = str(node.get("role", "")).lower()
            node_name = str(node.get("name", ""))
            if not node_name:
                continue

            # Weightings:
            # 1. Role match: 0.35 weight
            # 2. Levenshtein text similarity: 0.35 weight
            # 3. LCS text similarity: 0.30 weight
            role_score = 1.0 if (target_role == node_role or target_role in ("text", "generic", "")) else 0.2
            lev_score = levenshtein_similarity(target_name, node_name)
            lcs_sc = lcs_similarity(target_name, node_name)

            total_score = (0.35 * role_score) + (0.35 * lev_score) + (0.30 * lcs_sc)

            if total_score > best_score:
                best_score = total_score
                best_node = node

        if best_node and best_score >= self.confidence_threshold:
            matched_role = best_node.get("role", target_role or "text")
            matched_name = best_node.get("name", "")

            # Construct canonical Playwright locator
            if matched_role in ("button", "link", "textbox", "checkbox", "radio", "combobox", "tab"):
                healed_loc = f"page.getByRole('{matched_role}', {{ name: '{matched_name}' }})"
            else:
                healed_loc = f"page.getByText('{matched_name}')"

            return HealedCandidate(
                original_locator=broken_locator,
                healed_locator=healed_loc,
                role=matched_role,
                original_name=target_name,
                matched_name=matched_name,
                confidence_score=round(best_score, 3),
                token_cost=0.00
            )

        return None
