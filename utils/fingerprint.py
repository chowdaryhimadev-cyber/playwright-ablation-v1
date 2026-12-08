"""
utils/fingerprint.py
====================
Deterministic DOM PageFingerprint and Action-Stall Loop Detector.
Clean-room implementation conforming to AGENTS.md Protocol v5.
"""

import hashlib
from typing import Any, Dict, List


class PageFingerprint:
    """
    Lightweight, deterministic fingerprint of the browser DOM state.
    Keyed on URL, interactive element count, and SHA-256 hash of visible text.
    """

    def __init__(self, url: str, element_count: int, text: str):
        self.url = (url or "").strip().rstrip("/")
        self.element_count = int(element_count)
        raw_bytes = (text or "").encode("utf-8", errors="replace")
        self.text_hash = hashlib.sha256(raw_bytes).hexdigest()[:16]

    @property
    def key(self) -> str:
        return f"{self.url}::{self.element_count}::{self.text_hash}"

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, PageFingerprint):
            return False
        return self.key == other.key

    def __repr__(self) -> str:
        return f"PageFingerprint({self.key})"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url,
            "element_count": self.element_count,
            "text_hash": self.text_hash,
            "key": self.key,
        }


class LoopDetector:
    """
    Rolling window action-state tracker that detects infinite loops,
    action stalls, and repeated unproductive DOM mutations.
    """

    def __init__(self, window_size: int = 10, stall_threshold: int = 3):
        self.window_size = window_size
        self.stall_threshold = stall_threshold
        self.history: List[PageFingerprint] = []

    def record_state(self, url: str, element_count: int, text: str) -> PageFingerprint:
        fp = PageFingerprint(url=url, element_count=element_count, text=text)
        self.history.append(fp)
        if len(self.history) > self.window_size:
            self.history.pop(0)
        return fp

    def is_stalled(self) -> bool:
        """
        Returns True if the last stall_threshold consecutive states have identical fingerprints.
        """
        if len(self.history) < self.stall_threshold:
            return False

        last_fps = self.history[-self.stall_threshold:]
        first_key = last_fps[0].key
        return all(fp.key == first_key for fp in last_fps)

    def consecutive_stall_count(self) -> int:
        """Returns the number of trailing states that share the current fingerprint."""
        if not self.history:
            return 0
        current_key = self.history[-1].key
        count = 0
        for fp in reversed(self.history):
            if fp.key == current_key:
                count += 1
            else:
                break
        return count

    def reset(self) -> None:
        self.history.clear()
