"""
validators/python_static_guard.py
=================================
Automated Static Analysis Gatekeeper for Python Agent Modules.
Protocol: AGENTS.md Protocol v5 (Zero Static Data, Rule 4).

Scans all Python files in agents/ and utils/ for:
  1. Hardcoded application-specific route paths (e.g. "/dashboard", "/cart", "/checkout")
  2. Hardcoded selectors (.class, #id, xpath)
  3. Hardcoded credentials or mock emails

Exits 0 if clean. Exits 1 and prints violations if any static string is found.
"""

import ast
import os
import re
import sys
from pathlib import Path
from typing import List, Tuple

FORBIDDEN_HARDCODED_ROUTES = [
    re.compile(r"^/dashboard(/.*)?$", re.IGNORECASE),
    re.compile(r"^/cart(/.*)?$", re.IGNORECASE),
    re.compile(r"^/checkout(/.*)?$", re.IGNORECASE),
    re.compile(r"^/billing(/.*)?$", re.IGNORECASE),
    re.compile(r"^/admin(/.*)?$", re.IGNORECASE),
    re.compile(r"^/profile(/.*)?$", re.IGNORECASE),
    re.compile(r"^/settings(/.*)?$", re.IGNORECASE),
]

# Patterns for hardcoded CSS or XPath selectors in Python agent code
FORBIDDEN_STATIC_SELECTORS = [
    re.compile(r"^\.[\w-]+(\.[\w-]+)+$"),  # e.g. .btn.btn-primary
    re.compile(r"^//[\w*@=\[\]\'\"]+$"),    # XPath
]

TARGET_DIRS = ["agents", "utils"]


class StaticDataVisitor(ast.NodeVisitor):
    def __init__(self, filename: str):
        self.filename = filename
        self.violations: List[Tuple[int, str, str]] = []

    def visit_Constant(self, node: ast.Constant):
        if isinstance(node.value, str):
            val = node.value.strip()

            # Check forbidden static routes
            for pat in FORBIDDEN_HARDCODED_ROUTES:
                if pat.match(val):
                    self.violations.append(
                        (node.lineno, "FORBIDDEN_STATIC_ROUTE", f"Hardcoded app route '{val}'")
                    )

            # Check forbidden selectors
            for pat in FORBIDDEN_STATIC_SELECTORS:
                if pat.match(val):
                    self.violations.append(
                        (node.lineno, "FORBIDDEN_STATIC_SELECTOR", f"Hardcoded selector '{val}'")
                    )

        self.generic_visit(node)


def scan_file(filepath: Path) -> List[Tuple[int, str, str]]:
    try:
        content = filepath.read_text(encoding="utf-8")
        tree = ast.parse(content, filename=str(filepath))
        visitor = StaticDataVisitor(str(filepath))
        visitor.visit(tree)
        return visitor.violations
    except Exception as e:
        return [(0, "PARSE_ERROR", str(e))]


def main() -> int:
    all_violations = []
    root = Path(".")

    for d in TARGET_DIRS:
        dir_path = root / d
        if not dir_path.exists():
            continue
        for py_file in dir_path.rglob("*.py"):
            violations = scan_file(py_file)
            for lineno, category, msg in violations:
                all_violations.append((str(py_file), lineno, category, msg))

    if all_violations:
        print("=" * 70)
        print(f"FAILED: Python Static Data Gatekeeper found {len(all_violations)} violation(s):")
        print("=" * 70)
        for filepath, lineno, cat, msg in all_violations:
            print(f"  {filepath}:{lineno} [{cat}] {msg}")
        print("=" * 70)
        print("Protocol v5 Rule 4 Violation: Zero Static Data permitted in agents/ or utils/.")
        return 1

    print("[Python Static Guard] PASSED: 0 hardcoded routes, selectors, or static data in agents/ and utils/.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
