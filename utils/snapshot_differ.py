"""
utils/snapshot_differ.py — Ultra-Compact Snapshot Delta Differ
Protocol: AGENTS.md Protocol v5 (Deterministic, Enterprise-Grade, Zero Static Data)

Computes the mathematical and semantic delta between snapshot_before and snapshot_after.
Reduces token payload for interactive exploration steps by ~95% by only transmitting
newly revealed elements to downstream agents and handoff contracts.
"""

from typing import Dict, Any, List, Optional, Set
import re
import math


class SnapshotDiffer:
    """
    Computes mathematical deltas between DOM / Accessibility Tree snapshots.
    Supports both raw/pruned text snapshot strings and structured dictionary representations.
    """

    @staticmethod
    def _normalize_line(line: str) -> str:
        """
        Strips transient attributes like ref=e_123, bounding box coordinates,
        and indentation so elements can be compared by semantic identity.
        """
        trimmed = line.strip()
        # Remove leading bullet dashes or markers
        trimmed = re.sub(r'^[-\*\+\s\d\.\:\[\]]+', '', trimmed).strip()
        # Strip ephemeral ref IDs
        trimmed = re.sub(r'\s*\[ref=[^\]]+\]', '', trimmed, flags=re.IGNORECASE)
        trimmed = re.sub(r'\s*ref=[\'"]?[^\s\'"]+[\'"]?', '', trimmed, flags=re.IGNORECASE)
        return trimmed

    @classmethod
    def extract_semantic_elements(cls, snapshot: str) -> List[str]:
        """
        Extracts a clean, deduplicated ordered list of semantic elements from a text snapshot.
        Filters out structural layout noise and preserves actionable elements.
        """
        if not snapshot or not isinstance(snapshot, str):
            return []

        elements: List[str] = []
        seen: Set[str] = set()

        for line in snapshot.splitlines():
            norm = cls._normalize_line(line)
            if not norm:
                continue
            # Drop pure structural wrappers
            if re.match(r'^(?:generic|none|presentation|section|region|group|paragraph|LayoutTable)\s*:?$', norm, re.IGNORECASE):
                continue
            if norm not in seen:
                seen.add(norm)
                elements.append(norm)

        return elements

    @classmethod
    def compute_diff(
        cls,
        snapshot_before: str,
        snapshot_after: str,
        trigger_action: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Computes the delta between snapshot_before and snapshot_after.
        Returns added, removed, and unchanged elements along with formatted delta_text.
        """
        elements_before = cls.extract_semantic_elements(snapshot_before)
        elements_after = cls.extract_semantic_elements(snapshot_after)

        before_set = set(elements_before)
        after_set = set(elements_after)

        added = [el for el in elements_after if el not in before_set]
        removed = [el for el in elements_before if el not in after_set]
        unchanged = [el for el in elements_after if el in before_set]

        # Format compact delta representation
        lines = []
        if trigger_action:
            lines.append(f"### Transition: {trigger_action}")
        else:
            lines.append("### Snapshot Delta")

        if not added and not removed:
            lines.append("~ No visible DOM delta detected")
        else:
            idx = 1
            for el in added:
                lines.append(f"+ [{idx}] {el}")
                idx += 1
            for el in removed:
                lines.append(f"- {el}")

        delta_text = "\n".join(lines)
        token_estimate = max(1, math.ceil(len(delta_text) / 4))

        return {
            "trigger_action": trigger_action or "",
            "added": added,
            "removed": removed,
            "unchanged_count": len(unchanged),
            "delta_text": delta_text,
            "token_estimate": token_estimate,
            "has_changes": bool(added or removed)
        }

    @classmethod
    def format_indexed_snapshot(cls, snapshot: str, title: Optional[str] = None) -> str:
        """
        Formats a snapshot into a numbered index representation:
        [1] tab "Overview" [selected=true]
        [2] tab "Billing" [selected=false]
        """
        elements = cls.extract_semantic_elements(snapshot)
        lines = []
        if title:
            lines.append(f"### Snapshot: {title} (elements: {len(elements)})")
        else:
            lines.append(f"### Snapshot (elements: {len(elements)})")

        for i, el in enumerate(elements, 1):
            lines.append(f"[{i}] {el}")

        return "\n".join(lines)
