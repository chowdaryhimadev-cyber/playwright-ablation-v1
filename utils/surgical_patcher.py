"""Deterministic SEARCH/REPLACE patching (Aider-style, fuzzy replacement disabled)
plus an AutoCodeRover-style PatchIndex for bounded reflection loops."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

_HEAD_RE = re.compile(r"^<{5,9} SEARCH\s*$")
_DIVIDER_RE = re.compile(r"^={5,9}\s*$")
_UPDATED_RE = re.compile(r"^>{5,9} REPLACE\s*$")


def parse_search_replace_blocks(text: str) -> list[tuple[str, str]]:
    """Parse SEARCH/REPLACE blocks. Lines outside blocks (incl. outer markdown fences) are ignored."""
    blocks: list[tuple[str, str]] = []
    state = "outside"
    search: list[str] = []
    replace: list[str] = []
    for line in (text or "").splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if state == "outside":
            if _HEAD_RE.match(bare):
                state, search, replace = "search", [], []
        elif state == "search":
            if _DIVIDER_RE.match(bare):
                state = "replace"
            else:
                search.append(line)
        else:
            if _UPDATED_RE.match(bare):
                blocks.append(("".join(search), "".join(replace)))
                state = "outside"
            else:
                replace.append(line)
    return blocks


def _perfect_replace(whole_lines, part_lines, replace_lines):
    part_tup = tuple(part_lines)
    n = len(part_lines)
    for i in range(len(whole_lines) - n + 1):
        if tuple(whole_lines[i:i + n]) == part_tup:
            return "".join(whole_lines[:i] + replace_lines + whole_lines[i + n:])
    return None


def _match_but_for_leading_whitespace(whole_lines, part_lines):
    if len(whole_lines) != len(part_lines):
        return None
    if not all(w.lstrip() == p.lstrip() for w, p in zip(whole_lines, part_lines)):
        return None
    add = {w[: len(w) - len(p)] for w, p in zip(whole_lines, part_lines) if w.strip()}
    if len(add) != 1:
        return None
    return add.pop()


def _replace_part_with_missing_leading_whitespace(whole_lines, part_lines, replace_lines):
    leading = [len(p) - len(p.lstrip()) for p in part_lines if p.strip()]
    leading += [len(p) - len(p.lstrip()) for p in replace_lines if p.strip()]
    if leading and min(leading):
        k = min(leading)
        part_lines = [p[k:] if p.strip() else p for p in part_lines]
        replace_lines = [p[k:] if p.strip() else p for p in replace_lines]
    n = len(part_lines)
    for i in range(len(whole_lines) - n + 1):
        add = _match_but_for_leading_whitespace(whole_lines[i:i + n], part_lines)
        if add is None:
            continue
        new_replace = [add + r if r.strip() else r for r in replace_lines]
        return "".join(whole_lines[:i] + new_replace + whole_lines[i + n:])
    return None


def _perfect_or_whitespace(whole_lines, part_lines, replace_lines):
    res = _perfect_replace(whole_lines, part_lines, replace_lines)
    if res is not None:
        return res
    return _replace_part_with_missing_leading_whitespace(whole_lines, part_lines, replace_lines)


def _try_dotdotdots(whole: str, part: str, replace: str):
    pattern = re.compile(r"(^\s*\.\.\.\n)", re.MULTILINE | re.DOTALL)
    part_pieces = re.split(pattern, part)
    replace_pieces = re.split(pattern, replace)
    if len(part_pieces) != len(replace_pieces):
        return None
    if len(part_pieces) == 1:
        return None
    if any(a != b for a, b in zip(part_pieces[1::2], replace_pieces[1::2])):
        return None
    for p, r in zip(part_pieces[::2], replace_pieces[::2]):
        if not p and not r:
            continue
        if not p and r:
            if not whole.endswith("\n"):
                whole += "\n"
            whole += r
            continue
        if whole.count(p) != 1:
            return None
        whole = whole.replace(p, r, 1)
    return whole


def replace_most_similar_chunk(whole: str, part: str, replace: str) -> str | None:
    """4-tier deterministic replacement. Returns None on mismatch (no fuzzy replacement)."""
    if part and not part.endswith("\n"):
        part += "\n"
    if replace and not replace.endswith("\n"):
        replace += "\n"
    if not part:
        return whole + replace
    whole_lines = whole.splitlines(keepends=True)
    part_lines = part.splitlines(keepends=True)
    replace_lines = replace.splitlines(keepends=True)

    res = _perfect_or_whitespace(whole_lines, part_lines, replace_lines)
    if res is not None:
        return res
    if len(part_lines) > 2 and not part_lines[0].strip():
        res = _perfect_or_whitespace(whole_lines, part_lines[1:], replace_lines)
        if res is not None:
            return res
    return _try_dotdotdots(whole, part, replace)


def find_similar_lines(search_lines: str, content_lines: str, threshold: float = 0.6, context_lines: int = 5) -> str:
    s = search_lines.splitlines()
    c = content_lines.splitlines()
    if not s:
        return ""
    best_ratio, best_i, best_match = 0.0, 0, None
    for i in range(len(c) - len(s) + 1):
        chunk = c[i:i + len(s)]
        ratio = max(max(SequenceMatcher(None, s, chunk).ratio(), SequenceMatcher(None, "\n".join(s), "\n".join(chunk)).ratio()), SequenceMatcher(None, "\n".join(s), "\n".join(chunk)).ratio())
        if ratio > best_ratio:
            best_ratio, best_match, best_i = ratio, chunk, i
    if best_ratio < threshold or best_match is None:
        return ""
    if best_match[0] == s[0] and best_match[-1] == s[-1]:
        return "\n".join(best_match)
    end = min(len(c), best_i + len(s) + context_lines)
    start = max(0, best_i - context_lines)
    return "\n".join(c[start:end])


@dataclass
class PatchApplyResult:
    content: str
    passed: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    feedback: str = ""

    @property
    def ok(self) -> bool:
        return not self.failed


def apply_search_replace_blocks(content: str, blocks: list[tuple[str, str]], filename: str = "spec.ts") -> PatchApplyResult:
    passed: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    current = content
    for search, replace in blocks:
        updated = replace_most_similar_chunk(current, search, replace)
        if updated is None:
            failed.append((search, replace))
        else:
            current = updated
            passed.append((search, replace))
    feedback = ""
    if failed:
        parts = []
        for search, replace in failed:
            msg = f"# SearchReplaceNoExactMatch: This SEARCH block failed to exactly match lines in {filename}\n<<<<<<< SEARCH\n{search}=======\n{replace}>>>>>>> REPLACE\n"
            similar = find_similar_lines(search, content)
            if similar:
                msg += f"\nDid you mean to match some of these actual lines from {filename}?\n\n```\n{similar}\n```\n"
            if replace.strip() and replace in content:
                msg += f"\nAre you sure you need this SEARCH/REPLACE block?\nThe REPLACE lines are already in {filename}!\n"
            parts.append(msg)
        feedback = "\n".join(parts)
        feedback += (
            "\nThe SEARCH section must exactly match an existing block of lines including all white space, comments, indentation.\n"
        )
        if passed:
            feedback += (
                f"\nThe other {len(passed)} SEARCH/REPLACE block(s) were applied successfully.\n"
                "Don't re-send them. Just reply with fixed versions of the blocks above that failed to match.\n"
            )
    return PatchApplyResult(content=current, passed=passed, failed=failed, feedback=feedback)


@dataclass(frozen=True)
class PatchRecord:
    handle: str
    attempt: int
    stage: str
    passed: bool
    failure_reason: str = ""
    diff_preview: str = ""


class PatchIndex:
    """Bounded record of patch attempts and per-handle reflection feedback."""

    def __init__(self) -> None:
        self._records: list[PatchRecord] = []
        self._feedback: dict[str, list[str]] = {}

    @property
    def records(self) -> list[PatchRecord]:
        return list(self._records)

    def register(self, record: PatchRecord) -> None:
        self._records.append(record)

    def add_feedback(self, handle: str, feedback: str) -> None:
        self._feedback.setdefault(handle, []).append(feedback)

    def format_feedback_history(self) -> str:
        lines: list[str] = []
        for r in self._records:
            status = "PASSED" if r.passed else "FAILED"
            lines.append(f"[{r.handle}] attempt {r.attempt} stage={r.stage}: {status}")
            if r.failure_reason:
                lines.append(f"  reason: {r.failure_reason}")
            if r.diff_preview:
                lines.append(f"  diff: {r.diff_preview[:300]}")
            for fb in self._feedback.get(r.handle, []):
                lines.append(f"  feedback: {fb}")
        return "\n".join(lines)
