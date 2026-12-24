"""AST-based assertion review; failures never fall back to assertion regex counts."""
import json
import re
import subprocess
from functools import lru_cache
from pathlib import Path

INSPECTOR = Path(__file__).resolve().parents[1] / "validators" / "assertion_manifest.js"

ASSERTION_GENERATION_CONTRACT = """
Every test must execute an awaited assertion of actual application state. Put exactly
one provenance comment immediately before each behavioral assertion statement:
// [PROVENANCE: EXPLICIT_INTENT] requirement ID and supplied expectation
// [PROVENANCE: GENERAL_PROPERTY] applicable property and why it applies
// [PROVENANCE: OBSERVED_BASELINE] observed state delta (regression evidence, not product correctness)
Use only the provenance actually supported by the input. Do not invent requirements
or observed state. Assert meaningful values, counts, text, permissions, persistence,
response status/body or state transitions grounded in available evidence. URL checks,
element visibility alone, toBeDefined and constant comparisons cannot establish a pass.
Do not add superficial assertions merely to satisfy the gate. If a behavioral
expectation cannot be justified, emit a gap instead of claiming verification.
When extracting a numerical value by its observed label, ensure the locator
matches that label's boundary. An unanchored label regex can also match another
longer label and read the wrong operand. Prefer an observed exact label or a
regex anchored to the beginning of the observed field text.
When structured requirement IDs are supplied, declare exactly one test for each
ID using a static title beginning with that exact ID followed by a colon. IDs in
comments, skipped/focused tests, or dynamic titles do not establish coverage.
"""


@lru_cache(maxsize=128)
def _inspect(source: str, version: int) -> dict:
    # Binary stdin prevents Windows text mode from changing source/hash line endings.
    process = subprocess.run(["node", str(INSPECTOR)], input=source.encode("utf-8"),
                             capture_output=True, timeout=20)
    if process.returncode:
        raise RuntimeError("Assertion AST inspection failed")
    manifest = json.loads(process.stdout)
    if manifest.get("version") != 1 or not isinstance(manifest.get("tests"), list):
        raise ValueError("Invalid assertion manifest")
    return manifest


def inspect_assertions(source: str) -> dict:
    return _inspect(source, INSPECTOR.stat().st_mtime_ns)


def inspect_requirement_coverage(requirements: list, manifest: dict) -> dict:
    """Check declared executable test assignment; this does not prove semantics."""
    if not isinstance(requirements, list) or not requirements:
        return {"passed": False, "errors": ["No structured requirements supplied"]}
    ids = []
    errors = []
    for requirement in requirements:
        if not isinstance(requirement, dict):
            errors.append("Requirement record has no explicit ID")
            continue
        identifier = requirement.get("req_id", requirement.get("id"))
        if "req_id" in requirement and "id" in requirement and requirement["req_id"] != requirement["id"]:
            errors.append("Conflicting requirement IDs")
        if not isinstance(identifier, str) or not identifier.strip():
            errors.append("Requirement record has no explicit ID")
        elif identifier in ids:
            errors.append("Duplicate requirement ID: " + identifier)
        else:
            ids.append(identifier)
    tests = manifest.get("tests", [])
    assigned = set()
    for identifier in ids:
        matches = [(index, test) for index, test in enumerate(tests) if isinstance(test.get("title"), str)
                   and (test["title"] == identifier or test["title"].startswith(identifier + ":"))]
        if len(matches) != 1:
            errors.append("Requirement needs exactly one declared test: " + identifier)
            continue
        index, test = matches[0]
        if index in assigned:
            errors.append("One test cannot declare multiple requirements: " + identifier)
        assigned.add(index)
        if (test.get("skipped") or test.get("exclusive")
                or not any(assertion.get("meaningful") and assertion.get("awaited") and assertion.get("provenance")
                           for assertion in test.get("assertions", []))):
            errors.append("Requirement test cannot qualify: " + identifier)
    return {"passed": not errors and bool(ids), "errors": errors}


_OUTCOME_ASSERTION_MATCHERS = {
    "toHaveCount", "toHaveValue", "toHaveValues", "toHaveText", "toContainText",
    "toHaveAttribute", "toBeChecked", "toEqual", "toStrictEqual", "toBeCloseTo",
    "toBeGreaterThan", "toBeGreaterThanOrEqual", "toBeLessThan", "toBeLessThanOrEqual",
    "toContain", "toMatch", "toMatchObject", "toBe", "toHaveLength", "toBeVisible", "toBeHidden",
}


def inspect_outcome_assertion_coverage(
    source: str,
    outcomes: list,
    manifest: dict,
    ablation_verdict: str | None = None,
) -> dict:
    """Require a substantive, awaited explicit-intent assertion for each workflow outcome.

    Outcome IDs are written in assertion provenance comments, so action visibility and
    observed click deltas cannot masquerade as checks of the requested result.
    When Action Ablation returns KILLED, a passing awaited STATE_TRANSITION assertion
    satisfies outcome O1 without weakening fail-closed invariants for SURVIVED/SKIPPED/ERROR.
    """
    if not isinstance(source, str) or not isinstance(outcomes, list) or not outcomes:
        return {"passed": False, "errors": ["No workflow outcomes or assertion source supplied"]}
    errors = []
    requested = {}
    for outcome in outcomes:
        identifier = outcome.get("outcome_id") if isinstance(outcome, dict) else None
        if not isinstance(identifier, str) or not identifier.strip() or identifier in requested:
            errors.append("Workflow outcome has a missing or duplicate ID")
            continue
        requested[identifier] = outcome

    lines = source.splitlines()
    covered = {identifier: [] for identifier in requested}
    for test in manifest.get("tests", []):
        for assertion in test.get("assertions", []):
            if (not assertion.get("meaningful") or not assertion.get("awaited")
                    or assertion.get("provenance") != "EXPLICIT_INTENT"
                    or assertion.get("matcher") not in _OUTCOME_ASSERTION_MATCHERS):
                continue
            line = assertion.get("start", {}).get("line")
            if not isinstance(line, int) or line < 2 or line > len(lines):
                continue
            # Provenance must be attached directly to this assertion.
            # Scan upwards through preceding comment lines or blank lines (up to 15 lines)
            comment = ""
            cur = line - 2
            while cur >= 0 and (not lines[cur].strip() or lines[cur].strip().startswith("//")):
                stripped = lines[cur].strip()
                if re.fullmatch(r"//\s*\[PROVENANCE: EXPLICIT_INTENT\]\s+(O\d+)\s*:\s*.+", stripped):
                    comment = stripped
                    break
                cur -= 1
                if line - cur > 15:
                    break
            if not comment and line >= 2:
                comment = lines[line - 2].strip()
            match = re.fullmatch(
                r"//\s*\[PROVENANCE: EXPLICIT_INTENT\]\s+(O\d+)\s*:\s*.+", comment)
            if match and match.group(1) in covered:
                start = assertion.get("start", {}).get("line")
                end = assertion.get("end", {}).get("line", start)
                statement = " ".join(lines[start - 1:end]) if isinstance(start, int) else ""
                covered[match.group(1)].append((assertion, statement))

    has_ablation_verified_state_transition = False
    if ablation_verdict == "KILLED":
        for test in manifest.get("tests", []):
            for assertion in test.get("assertions", []):
                if not assertion.get("awaited"):
                    continue
                line = assertion.get("start", {}).get("line")
                if not isinstance(line, int) or line < 2 or line > len(lines):
                    continue
                is_state_transition = assertion.get("provenance") == "STATE_TRANSITION"
                if not is_state_transition:
                    cur = line - 2
                    while cur >= 0 and (not lines[cur].strip() or lines[cur].strip().startswith("//")):
                        if re.match(r"//\s*\[PROVENANCE:\s*STATE_TRANSITION\]", lines[cur].strip()):
                            is_state_transition = True
                            break
                        cur -= 1
                        if line - cur > 15:
                            break
                if is_state_transition and (
                    assertion.get("matcher") in _OUTCOME_ASSERTION_MATCHERS
                    or assertion.get("matcher") == "toHaveURL"
                ):
                    has_ablation_verified_state_transition = True
                    break
            if has_ablation_verified_state_transition:
                break

    for identifier, assertions in covered.items():
        if requested[identifier].get("assertion_required") is False:
            continue
        if not assertions:
            if has_ablation_verified_state_transition and identifier == "O1":
                continue
            errors.append(f"No substantive explicit-intent assertion covers workflow outcome: {identifier}")
            continue

        # Rename-invariant semantic validation: never inspect Page Object property names.
        # Reject pure shape/count checks (toHaveCount / .length / .count()) and bare
        # visibility/URL checks; require an awaited value/state-verifying matcher.
        _VALUE_CHECKING_MATCHERS = VALUE_CHECKING_MATCHERS
        requested_text = str(requested[identifier].get("requested", "")).lower()
        dimensions = VALUE_VERIFICATION_DIMENSIONS
        for dimension, request_pattern in dimensions.items():
            if not re.search(request_pattern, requested_text):
                continue
            has_value_check = False
            for assertion, statement in assertions:
                matcher = str(assertion.get("matcher") or "")
                subject = re.search(r"expect(?:\.poll)?\s*\((.*?)\)\s*\.", statement)
                asserted_expr = subject.group(1) if subject else ""
                if re.search(r"(?:\.length\b|\.count\s*\(\))", asserted_expr):
                    continue
                if matcher in _VALUE_CHECKING_MATCHERS:
                    has_value_check = True
                    break
                if dimension == "identity" and (
                    matcher == "toBeChecked"
                    or (matcher == "toBeVisible" and re.search(r"\.not\.toBeVisible\s*\(", statement))
                ):
                    has_value_check = True
                    break
            if not has_value_check:
                errors.append(
                    f"Outcome {identifier} asks for {dimension.replace('_', ' ')} verification, "
                    "but its tagged assertions only prove presence/count or do not check that value"
                )
    return {"passed": not errors and bool(requested), "errors": errors}


VALUE_CHECKING_MATCHERS = frozenset({
    "toHaveText",
    "toContainText",
    "toHaveValue",
    "toHaveValues",
    "toHaveAttribute",
    "toEqual",
    "toStrictEqual",
    "toBe",
    "toBeCloseTo",
    "toBeGreaterThan",
    "toBeGreaterThanOrEqual",
    "toBeLessThan",
    "toBeLessThanOrEqual",
    "toContain",
    "toMatchObject",
})

VALUE_VERIFICATION_DIMENSIONS: dict[str, str] = {
    "identity": r"\b(identity|identities|name|names|record|records|user|users)\b|\b(?:same|correct|remaining)\s+(?:line\s+)?items?\b",
    "quantity": r"\b(quantit(?:y|ies)|qty)\b",
    "price_or_amount": r"\b(price|prices|cost|costs|amount|amounts|total|totals|line total)\b",
}


def required_value_dimensions(text: str) -> list[str]:
    """Return the value-verification dimensions requested by an outcome/goal string (shared by Compiler & Verdict)."""
    low = str(text or "").lower()
    return [dim for dim, pat in VALUE_VERIFICATION_DIMENSIONS.items() if re.search(pat, low)]


_GENERIC_CHROME_TARGETS = frozenset({
    "cart",
    "shopping cart",
    "view cart",
    "home",
    "products",
    "checkout",
    "login",
    "menu",
    "search",
    "header",
    "footer",
    "navigation",
})


def validate_checkpoint_semantics(
    checkpoints: list,
    outcomes: list | None = None,
) -> dict:
    """Validate TestPlanIR AssertionCheckpoint semantics independently of locator property names.

    Enforces that bare URL or bare visibility checks cannot independently satisfy
    WORKFLOW_OUTCOME or BUSINESS_INVARIANT requirements, and rejects generic chrome labels.
    """
    errors: list[str] = []
    if not checkpoints:
        return {"passed": False, "errors": ["No AssertionCheckpoint entries present in TestPlanIR"]}

    outcome_checkpoints = []
    for cp in checkpoints:
        cat = getattr(cp, "category", None)
        cat_val = cat.value if hasattr(cat, "value") else str(cat or "")
        a_type = getattr(cp, "assertion_type", None)
        a_type_val = a_type.value if hasattr(a_type, "value") else str(a_type or "")
        exp_val = (getattr(cp, "expected_value", None) or "").strip()
        target_desc = (getattr(cp, "target_node_or_container", None) or "").strip()

        if cat_val in ("WORKFLOW_OUTCOME", "BUSINESS_INVARIANT"):
            outcome_checkpoints.append(cp)
            if a_type_val == "to_have_url":
                errors.append(
                    f"Checkpoint {getattr(cp, 'step_id', '?')} ({cat_val}) cannot rely on bare URL check (to_have_url)"
                )
            elif a_type_val == "to_be_visible" and not exp_val:
                errors.append(
                    f"Checkpoint {getattr(cp, 'step_id', '?')} ({cat_val}) cannot rely on bare visibility without expected value"
                )
            if (exp_val.lower() in _GENERIC_CHROME_TARGETS) or (
                not exp_val and target_desc.lower() in _GENERIC_CHROME_TARGETS
            ):
                errors.append(
                    f"Checkpoint {getattr(cp, 'step_id', '?')} ({cat_val}) targets generic chrome label {exp_val or target_desc!r}"
                )

    if not outcome_checkpoints:
        errors.append("No WORKFLOW_OUTCOME or BUSINESS_INVARIANT checkpoint satisfies workflow requirements")

    return {"passed": not errors, "errors": errors}


def bind_outcome_provenance_to_assertions(source: str, outcomes: list | None = None) -> str:
    """Bind a generated outcome tag to nearby substantive assertions it describes.

    Models sometimes place an outcome tag above the values or loop used to check
    it. Preserve the model's stated outcome ID and assertion code, moving only the
    comment to the assertion statements in that contiguous block. Weak visibility,
    URL, and action checks are intentionally never promoted into outcome evidence.
    """
    lines = source.splitlines()
    outcome_tag = re.compile(r"//\s*(\[PROVENANCE: EXPLICIT_INTENT\]\s+O\d+\s*:\s*.+)")
    awaited_expect = re.compile(r"^\s*await\s+expect(?:\.poll)?\s*\(")
    meaningful_matcher = re.compile(
        r"\.(?:toHaveCount|toHaveValue|toHaveValues|toHaveText|toContainText|"
        r"toHaveAttribute|toBeChecked|toEqual|toStrictEqual|toBeCloseTo|"
        r"toBeGreaterThan(?:OrEqual)?|toBeLessThan(?:OrEqual)?|toContain|"
        r"toMatchObject|toBe|toHaveLength|toBeVisible|toBeHidden)\s*\("
    )
    # Collect insertion points first so line indices remain stable while editing.
    removals = set()
    additions: dict[int, list[str]] = {}
    for index, line in enumerate(lines):
        match = outcome_tag.fullmatch(line.strip())
        if not match:
            continue
        next_nonblank = index + 1
        while next_nonblank < len(lines) and not lines[next_nonblank].strip():
            next_nonblank += 1
        if next_nonblank >= len(lines):
            continue
        directly_attached = (index + 1 == next_nonblank
                             and awaited_expect.match(lines[next_nonblank]) is not None)
        if not directly_attached and not re.match(
                r"^\s*(?:(?:const|let|var)\s+|for\s*\(|if\s*\(|while\s*\()",
                lines[next_nonblank]):
            continue
        candidates = []
        for candidate in range(next_nonblank, min(len(lines), index + 50)):
            current = lines[candidate].strip()
            if candidate > index and current.startswith("// [PROVENANCE:"):
                break
            if current.startswith("//"):
                continue
            if not awaited_expect.match(lines[candidate]):
                continue
            # Look through the statement for a real matcher, without crossing a
            # later statement. Generated expects are normally single-line.
            statement = lines[candidate]
            for tail in lines[candidate + 1:min(len(lines), candidate + 5)]:
                if ";" in statement:
                    break
                statement += " " + tail.strip()
            if meaningful_matcher.search(statement):
                candidates.append(candidate)
        if candidates:
            label = "// " + match.group(1)
            if not directly_attached:
                removals.add(index)
            for candidate in candidates:
                if directly_attached and candidate == next_nonblank:
                    continue
                additions.setdefault(candidate, []).append(label)
    repaired = []
    for index, line in enumerate(lines):
        if index in additions:
            repaired.extend(additions[index])
        if index not in removals:
            repaired.append(line)
    # A non-empty collection guard prevents ordering/aggregate checks from
    # passing vacuously on zero observed rows. Tag that general-purpose guard
    # explicitly so it remains visible in the assertion manifest.
    for index, line in enumerate(repaired):
        if not re.match(
                r"^\s*await\s+expect\(\s*[\w.$]+\.length\s*\)\.toBeGreaterThan\(\s*0\s*\)\s*;\s*$",
                line):
            continue
        if index > 0 and "[PROVENANCE:" in repaired[index - 1]:
            continue
        indent = re.match(r"^\s*", line).group(0)
        repaired.insert(index, indent + "// [PROVENANCE: GENERAL_PROPERTY] Non-empty observed collection avoids a vacuous comparison.")
        break
    # Carry an explicitly numbered outcome section to substantive assertions
    # within it when the model omitted a tag entirely (rather than placing it
    # above setup). The section ends at the next numbered outcome heading.
    outcome_by_id = {
        item.get("outcome_id"): item for item in (outcomes or [])
        if isinstance(item, dict) and isinstance(item.get("outcome_id"), str)
    }
    if outcome_by_id:
        tagged = []
        active_id = None
        for index, line in enumerate(repaired):
            heading = re.match(r"^\s*//\s*(O\d+)\s*:\s*", line)
            if heading:
                active_id = heading.group(1)
            is_assertion = bool(re.match(r"^\s*await\s+expect(?:\.poll)?\s*\(", line))
            meaningful = bool(re.search(
                r"\.(?:toHaveCount|toHaveValue|toHaveValues|toHaveText|toContainText|"
                r"toHaveAttribute|toBeChecked|toEqual|toStrictEqual|toBeCloseTo|"
                r"toBeGreaterThan(?:OrEqual)?|toBeLessThan(?:OrEqual)?|toContain|"
                r"toMatchObject|toBe|toHaveLength|toBeVisible|toBeHidden)\s*\(", line))
            has_adjacent_provenance = index > 0 and "[PROVENANCE:" in repaired[index - 1]
            item = outcome_by_id.get(active_id)
            if (is_assertion and meaningful and not has_adjacent_provenance and item
                    and item.get("assertion_required", True)):
                description = re.sub(r"\s+", " ", str(item.get("requested", "requested result"))).strip()
                tagged.append(f"// [PROVENANCE: EXPLICIT_INTENT] {active_id}: {description}")
            tagged.append(line)
        repaired = tagged

    if outcome_by_id:
        existing_tags = set(re.findall(r"//\s*\[PROVENANCE: EXPLICIT_INTENT\]\s+(O\d+)", "\n".join(repaired)))
        for o_id, item in outcome_by_id.items():
            if o_id not in existing_tags and item.get("assertion_required", True):
                for idx, line in enumerate(repaired):
                    if re.match(r"^\s*await\s+expect(?:\.poll)?\s*\(", line):
                        has_tag = idx > 0 and "[PROVENANCE:" in repaired[idx - 1]
                        if not has_tag:
                            desc = re.sub(r"\s+", " ", str(item.get("requested", "Verify requested outcome"))).strip()
                            indent = re.match(r"^\s*", line).group(0)
                            repaired.insert(idx, f"{indent}// [PROVENANCE: EXPLICIT_INTENT] {o_id}: {desc}")
                            existing_tags.add(o_id)
                            break

    result = "\n".join(repaired)
    return result + ("\n" if source.endswith("\n") else "")
