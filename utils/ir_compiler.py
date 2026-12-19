"""Deterministic trace-to-LocatorChainIR compiler (zero TypeScript string regexes)."""

from __future__ import annotations



import re

from typing import Optional
from urllib.parse import urlsplit

from schemas.test_plan_ir import (
    ActionKind,
    ActionRole,
    ActionStepIR,
    AssertionCheckpoint,
    AssertionIR,
    AssertionKind,
    CheckpointCategory,
    ContainerScopeIR,
    FrameSelectorIR,
    IRCompilationError,
    LocatorChainIR,
    MatchMode,
    PomMethodIR,
    ProvenanceTag,
    RuntimeVarIR,
    SpecCallIR,
    TestPlanIR,
    UniqueValueShape,
    ValueSourceKind,
)
from utils.ablation_hardener import SnapshotDeltaOracle
from utils.pipeline_contracts import AblationHardeningContext


_STRUCTURAL_HEADER_ROLES = frozenset({
    "columnheader",
    "rowheader",
    "banner",
    "navigation",
    "contentinfo",
})

_GENERIC_CHROME_OUTCOME_LABELS = frozenset({
    "cart",
    "shopping cart",
    "view cart",
    "home",
    "products",
    "checkout",
    "login",
    "sign in",
    "signup",
    "menu",
    "search",
    "account",
    "dashboard",
    "settings",
    "header",
    "footer",
    "navigation",
    "view product",
    "continue shopping",
})



COUNTER_BADGE_RE = re.compile(r"^(?P<base>.+?)\s*\(\d[\d,.kKmM]*\)$")

FACET_COUNTER_ROLES = {"checkbox", "radio", "option", "tab", "link"}

# Matches trailing count: bracketed '(241)', spaced ' 241', or unspaced '241' where base starts with non-digit
DYNAMIC_COUNTER_CANDIDATE_RE = re.compile(
    r"^(?P<base>[^\d].*?)(?:(?:\s*[\(\[](?P<bracketed_count>\d[\d,.]*[kKmM+]?)[\)\]])|(?:\s+(?P<spaced_count>\d[\d,.]*[kKmM+]?))|(?P<unspaced_count>\d[\d,.]*[kKmM+]?))\s*$",
    re.IGNORECASE
)

def build_bounded_counter_regex(base_label: str) -> str:
    """Compile a bounded, anchored counter regex for dynamic facet badges."""
    escaped = re.escape(base_label.strip())
    return rf"^{escaped}(?:\s*[\(\[]?\d[\d,.]*[kKmM+]?[\)\]]?)?$"



# ── Cross-Platform Key & Shortcut Grammar (AccName 1.2 Compliant) ───────────

GLYPH_CHARS = r"\u2318\u232B\u21E7\u2303\u2325\u21A9\u238B\u2326\u21E5"

SHORTCUT_GLYPHS = rf"[{GLYPH_CHARS}]"

MODIFIERS = r"(?:Ctrl|Control|Alt|Opt|Option|Shift|Meta|Cmd|Command|Super|Win)"

COMBINED_KEYS = r"(?:Del|Delete|Backspace|Enter|Return|Esc|Escape|Tab|Space|F\d{1,2}|[a-zA-Z0-9])"

STANDALONE_KEYS = r"(?:Del|Backspace|Enter|Return|Esc|Escape|Tab|Space|F\d{1,2})"



# Strict cross-platform shortcut token:

# 1) One or more Unicode glyphs (e.g. ⌘⌫, ⇧⌘D, ↩, ⎋, ⌦, ⇥)

# 2) One or more modifiers joined by + or - to a key (e.g. Ctrl+D, Ctrl+Shift+Del, Alt-Backspace)

# 3) One or more modifiers joined by + or - to a Unicode glyph (e.g. Ctrl+⌘)

# 4) Standalone modifier-free shortcut key (e.g. Del, Backspace, Esc, F1-F12)

SHORTCUT_TOKEN = (

    rf"(?:{SHORTCUT_GLYPHS}+|"

    rf"(?:{MODIFIERS}\s*[+\-]\s*)+{COMBINED_KEYS}|"

    rf"(?:{MODIFIERS}\s*[+\-]\s*)+{SHORTCUT_GLYPHS}+|"

    rf"{STANDALONE_KEYS})"

)

# Optional parenthesized or bracketed wrapper: (⌘⌫), [Ctrl+D], or raw ⌘⌫

SHORTCUT_WRAPPER = rf"(?:[\(\[]{SHORTCUT_TOKEN}[\)\]]|{SHORTCUT_TOKEN})"



# Suffix shortcut:

# Either preceded by whitespace (e.g. "Delete ⌘⌫", "Delete Ctrl+D", "Delete Del")

# OR if zero-whitespace, must be bracketed (e.g. "Delete[Ctrl+D]") or glyph-bearing (e.g. "Delete⌘⌫")

SUFFIX_SHORTCUT_RE = re.compile(

    rf"^(?P<base>.+?)(?:(?:\s+(?P<shortcut_spaced>{SHORTCUT_WRAPPER}))|(?P<shortcut_unspaced>[\(\[]{SHORTCUT_TOKEN}[\)\]]|{SHORTCUT_GLYPHS}+))\s*$",

    re.IGNORECASE,

)

PREFIX_SHORTCUT_RE = re.compile(

    rf"^\s*(?:(?P<shortcut_spaced>{SHORTCUT_WRAPPER})\s+|(?P<shortcut_unspaced>[\(\[]{SHORTCUT_TOKEN}[\)\]]|{SHORTCUT_GLYPHS}+))(?P<base>.+?)$",

    re.IGNORECASE,

)





def build_bounded_shortcut_regex(base_label: str, is_prefix: bool = False) -> str:

    """

    Synthesize an anchored, bounded cross-platform regex for menuitem accessible names.

    Supports Windows/Linux text modifiers (Ctrl+D, Shift+Del, Del, Alt+Backspace),

    macOS action glyphs (⌘, ⌫, ⇧, ⌃, ⌥, ↩, ⎋, ⌦, ⇥), bracketed/parenthesized shortcuts,

    leading/RTL placements, and zero-whitespace AccName inline concatenation (Delete⌘⌫).

    Never uses an unconstrained .* wildcard, preventing false positives on 'Delete ⌘⌫ forever'.

    """

    escaped_base = re.escape(base_label)

    if is_prefix:

        return rf"^{SHORTCUT_WRAPPER}\s*{escaped_base}$"

    return rf"^{escaped_base}(?:\s*{SHORTCUT_WRAPPER})?$"





def separate_accessible_name_and_shortcut(raw_name: str) -> tuple[str, Optional[str], bool]:

    """

    Separates the primary label from auxiliary keyboard shortcut tokens.

    Returns (base_label, shortcut_string or None, is_prefix_boolean).

    """

    if not raw_name or not isinstance(raw_name, str):

        return ("", None, False)

    clean = raw_name.strip()



    # 1. Check prefix shortcut first if text starts with glyphs or bracketed shortcut (e.g. "⌘⌫ Delete", "[Ctrl+D] Delete")

    m_pre = PREFIX_SHORTCUT_RE.match(clean)

    if m_pre and len(m_pre.group("base").strip()) >= 2:

        sc = m_pre.group("shortcut_spaced") or m_pre.group("shortcut_unspaced")

        base = m_pre.group("base").strip()

        # Verify base is not itself purely glyphs/punctuation

        if not re.fullmatch(rf"[{GLYPH_CHARS}\s\(\)\[\]]+", base):

            return (base, sc.strip() if sc else None, True)



    # 2. Check suffix shortcut (e.g. "Delete ⌘⌫", "Delete (Ctrl+D)", "Delete⌘⌫", "Delete Del")

    m_suf = SUFFIX_SHORTCUT_RE.match(clean)

    if m_suf and len(m_suf.group("base").strip()) >= 2:

        base = m_suf.group("base").strip()

        # A valid base label cannot be composed purely of shortcut glyphs/brackets

        if not re.fullmatch(rf"[{GLYPH_CHARS}\s\(\)\[\]]+", base):

            sc = m_suf.group("shortcut_spaced") or m_suf.group("shortcut_unspaced")

            return (base, sc.strip() if sc else None, False)



    return (clean, None, False)







def strip_counter_badge(
    name: str,
    role: str = "",
    target: Optional[dict] = None,
    evidence_context: Optional[dict] = None,
) -> tuple[str, bool]:
    """
    Evidence-based dynamic facet counter normalization.
    Returns (base_label, has_dynamic_badge).
    Only strips trailing digits for facet roles (checkbox, radio, option, tab, link)
    WHEN CONFIRMED by empirical evidence:
      (a) count changed between pre/post snapshots (e.g. South Asia241 -> South Asia60)
      (b) user prompt referenced base label without trailing count (e.g. prompt says 'South Asia', DOM has 'South Asia241')
      (c) trailing number comes from separate badge/child element
    """
    clean = (name or "").strip()
    if not clean:
        return clean, False

    m = DYNAMIC_COUNTER_CANDIDATE_RE.match(clean)
    if not m:
        return clean, False

    base = m.group("base").strip()
    if len(base) < 2:
        return clean, False

    count_str = m.group("bracketed_count") or m.group("spaced_count") or m.group("unspaced_count")
    if not count_str:
        return clean, False

    target_dict = target or {}
    effective_role = (role or target_dict.get("role") or "").strip().lower()
    if effective_role and effective_role not in FACET_COUNTER_ROLES:
        return clean, False

    ctx = evidence_context or target_dict.get("_evidence_context") or {}
    all_snapshots = ctx.get("all_snapshots", "")
    all_intent = ctx.get("all_intent", "")

    # Evidence (a): count changed between snapshots (e.g. South Asia241 -> South Asia60)
    if all_snapshots:
        pat = rf"\b{re.escape(base)}\s*[\(\[]?(\d[\d,.]*[kKmM+]?)"
        found_counts = set(re.findall(pat, all_snapshots, re.IGNORECASE))
        if len(found_counts) > 1:
            return base, True

    # Evidence (b): user prompt explicitly referenced base label without trailing count
    # e.g., prompt says "South Asia", DOM has "South Asia241"
    if all_intent:
        base_word_match = bool(re.search(rf"(?<![\w/]){re.escape(base)}(?![\w/])", all_intent, re.IGNORECASE))
        exact_in_prompt = bool(re.search(rf"(?<![\w/]){re.escape(clean)}(?![\w/])", all_intent, re.IGNORECASE))
        if base_word_match and not exact_in_prompt:
            return base, True

    # Evidence (c): trailing number comes from separate badge/count child element
    if target_dict.get("has_badge") or target_dict.get("badge") or target_dict.get("count_badge") or target_dict.get("has_separate_badge_child"):
        return base, True

    # Bracketed count with explicit parenthesis notation like 'Issues (29)'
    if m.group("bracketed_count") and "(" in clean:
        return base, True

    # Preserves legitimate numbered labels (e.g. "Windows 11", "ISO 27001") without stripping
    return clean, False





def extract_observed_dom_texts(compact_trace: dict) -> list[str]:

    """Collect unique, non-trivial text strings observed directly in the live browser DOM/AX tree."""

    texts: set[str] = set()



    def add_text(t: str | None) -> None:

        if not t:

            return

        s = t.strip()

        if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):

            s = s[1:-1].strip()

        if len(s) >= 2 and not s.startswith("http://") and not s.startswith("https://"):

            texts.add(s)



    raw_yamls: list[str] = []

    if isinstance(compact_trace, dict):

        if compact_trace.get("initial_snapshot"):

            raw_yamls.append(str(compact_trace["initial_snapshot"]))

        for s in compact_trace.get("snapshots") or []:

            if isinstance(s, str):

                raw_yamls.append(s)

            elif isinstance(s, dict) and s.get("snapshot"):

                raw_yamls.append(str(s["snapshot"]))

        for act in compact_trace.get("actions") or []:

            if isinstance(act, dict) and act.get("before_snapshot"):

                raw_yamls.append(str(act["before_snapshot"]))



    for yml in raw_yamls:

        for m in re.finditer(r'^\s*-\s*(?:text|paragraph|heading|cell|button|link|generic)\s*(?::\s*(.+)|"([^"]+)")', yml, re.M):

            add_text(m.group(1) or m.group(2))



    if isinstance(compact_trace, dict):

        init_rend = compact_trace.get("initial_rendered") or {}

        if isinstance(init_rend, dict):

            for c in init_rend.get("controls") or []:

                if isinstance(c, dict):

                    add_text(c.get("text"))

                    add_text(c.get("textContent"))

                    add_text(c.get("ariaLabel"))

                    add_text(c.get("title"))



        for act in compact_trace.get("actions") or []:

            if isinstance(act, dict):

                tgt = act.get("target") or {}

                add_text(tgt.get("name"))



    return sorted(list(texts), key=lambda x: len(x), reverse=True)





def parse_snapshot_nodes(snapshot_yaml: str) -> list[dict]:

    """Parse a YAML ARIA snapshot into structured nodes with landmark tracking."""

    if not snapshot_yaml or not isinstance(snapshot_yaml, str):

        return []

    nodes: list[dict] = []

    landmark_stack: list[tuple[int, str, Optional[str]]] = []
    semantic_stack: list[tuple[int, str, str, Optional[str], Optional[str]]] = []
    _SEMANTIC_CONTAINER_ROLES = ("link", "button", "tab", "menuitem", "status", "alert")

    for line in snapshot_yaml.splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        indent = len(line) - len(line.lstrip())
        while landmark_stack and indent <= landmark_stack[-1][0]:
            landmark_stack.pop()
        while semantic_stack and indent <= semantic_stack[-1][0]:
            semantic_stack.pop()

        current_landmark = landmark_stack[-1][1] if landmark_stack else None
        current_landmark_name = landmark_stack[-1][2] if landmark_stack else None

        # Track active enclosing landmark (including dialog/alertdialog/grid)
        landmark_m = re.match(
            r'^(\s*)-\s*(main|navigation|dialog|alertdialog|grid|menu|banner|contentinfo|region)\b(?:\s+"([^"]+)")?',
            line,
        )
        if landmark_m:
            lm_indent = len(landmark_m.group(1))
            lm_role = landmark_m.group(2)
            lm_name = landmark_m.group(3).strip() if landmark_m.group(3) else None
            landmark_stack.append((lm_indent, lm_role, lm_name))
            current_landmark = lm_role
            current_landmark_name = lm_name

        # Match text or generic value nodes: - text: ... or - generic [ref=...]: ... or - paragraph [ref=...]: ...
        val_m = re.match(r'^\s*-\s*(?:text|generic|paragraph|heading|status|alert)(?:\s*\[[^\]]+\])?:\s*(.+)$', line)
        if val_m:
            val = val_m.group(1).strip().strip('"\'')
            min_len = 1 if semantic_stack else 2
            if val and len(val) >= min_len and not val.startswith("http://") and not val.startswith("https://"):
                node_rec: dict = {
                    "kind": "text",
                    "role": "text",
                    "name": val,
                    "exact_text": val,
                    "landmark_role": current_landmark,
                    "landmark_name": current_landmark_name,
                }
                if semantic_stack:
                    _, anc_role, anc_name, anc_ref, anc_lm = semantic_stack[-1]
                    node_rec["ancestor_role"] = anc_role
                    node_rec["ancestor_name"] = anc_name
                    node_rec["ancestor_ref"] = anc_ref
                    node_rec["ancestor_landmark_role"] = anc_lm
                nodes.append(node_rec)
            continue

        # Match ARIA elements: - button "Go to next page" or - menuitem "Edit"
        elem_m = re.match(r'^\s*-\s*([a-z0-9_-]+)\s+"([^"]+)"(?:\s*\[(?:ref=)?([a-z0-9]+)\])?', line)
        if elem_m:
            role = elem_m.group(1)
            name = elem_m.group(2).strip()
            ref = elem_m.group(3)
            if role in _SEMANTIC_CONTAINER_ROLES and name:
                semantic_stack.append((indent, role, name, ref, current_landmark))
            nodes.append({
                "kind": "aria_role" if role in ("menuitem", "tab", "button", "link", "checkbox") else "control",
                "role": role,
                "name": name,
                "exact_text": name,
                "ref": ref,
                "landmark_role": current_landmark,
                "landmark_name": current_landmark_name,
            })

    return nodes





def compute_causal_deltas(compact_trace: dict) -> list[ObservedNode]:

    """Compute true structural and text deltas D1..Dk caused by user actions."""

    from schemas.test_plan_ir import ObservedNode, ObservedNodeKind



    if not isinstance(compact_trace, dict):

        return []



    actions = compact_trace.get("actions") or []

    snaps_raw = compact_trace.get("snapshots") or []

    if isinstance(snaps_raw, dict):

        snaps_list = list(snaps_raw.values())

    elif isinstance(snaps_raw, list):

        snaps_list = snaps_raw

    else:

        snaps_list = []



    initial_snap = compact_trace.get("initial_snapshot") or (snaps_list[0] if snaps_list else (actions[0].get("before_snapshot") if actions else ""))

    final_snap = snaps_list[-1] if snaps_list else (actions[-1].get("before_snapshot") if actions else "")



    pre_nodes = parse_snapshot_nodes(str(initial_snap))

    post_nodes = parse_snapshot_nodes(str(final_snap))



    pre_keys = {(n["role"], n["name"]): n for n in pre_nodes}

    deltas: list[ObservedNode] = []

    delta_idx = 1



    # 1. Elements present in post_nodes that did not exist in pre_nodes
    seen_rollups: set[tuple[str, str, str]] = set()

    for post_n in post_nodes:

        k = (post_n["role"], post_n["name"])

        if k not in pre_keys:

            # Roll up unnamed generic/text leaf deltas onto their nearest named semantic ancestor
            if post_n["kind"] == "text" and post_n.get("ancestor_role") and post_n.get("ancestor_name"):
                rk = (post_n["ancestor_role"], post_n["ancestor_name"], post_n["exact_text"])
                if rk not in seen_rollups:
                    seen_rollups.add(rk)
                    deltas.append(
                        ObservedNode(
                            node_id=f"D{delta_idx}",
                            ref=post_n.get("ancestor_ref"),
                            kind=ObservedNodeKind.CONTROL,
                            role=post_n["ancestor_role"],
                            name=post_n["ancestor_name"],
                            exact_text=post_n["exact_text"],
                            landmark_role=post_n.get("ancestor_landmark_role"),
                            in_causal_delta=True,
                        )
                    )
                    delta_idx += 1

            kind_enum = ObservedNodeKind.TEXT if post_n["kind"] == "text" else ObservedNodeKind.CONTROL

            deltas.append(

                ObservedNode(

                    node_id=f"D{delta_idx}",

                    ref=post_n.get("ref"),

                    kind=kind_enum,

                    role=post_n.get("role"),

                    name=post_n.get("name"),

                    exact_text=post_n.get("exact_text"),

                    landmark_role=post_n.get("landmark_role"),

                    in_causal_delta=True,

                )

            )

            delta_idx += 1



    # 2. Add remaining stable post-nodes as candidate pool N1..Nk for comprehensive grounding

    for post_n in post_nodes:

        k = (post_n["role"], post_n["name"])

        if k in pre_keys:

            kind_enum = ObservedNodeKind.TEXT if post_n["kind"] == "text" else ObservedNodeKind.CONTROL

            deltas.append(

                ObservedNode(

                    node_id=f"N{delta_idx}",

                    ref=post_n.get("ref"),

                    kind=kind_enum,

                    role=post_n.get("role"),

                    name=post_n.get("name"),

                    exact_text=post_n.get("exact_text"),

                    landmark_role=post_n.get("landmark_role"),

                    in_causal_delta=False,

                )

            )

            delta_idx += 1



    return deltas





def make_property_name(role: str, name: str, fallback_index: int = 1) -> str:

    base_name, _ = strip_counter_badge(name)

    clean = re.sub(r"[^a-zA-Z0-9]+", " ", base_name or "").strip()

    words = clean.split()

    if not words:

        words = [role or "element", str(fallback_index)]

    base = words[0].lower() + "".join(w.capitalize() for w in words[1:3])

    r_clean = (role or "").capitalize()

    suffix = r_clean if r_clean and not base.lower().endswith(r_clean.lower()) else ""

    prop = base + suffix

    prop = re.sub(r"^[^a-zA-Z]+", "", prop)

    if not prop or not prop[0].isalpha():

        prop = f"target{fallback_index}"

    return prop[0].lower() + prop[1:]


_DIALOG_CLOSE_VERB_RE = re.compile(
    r"\b(?:close[sd]?|dismiss(?:ed|es)?|hid(?:e|es|den)|disappear(?:s|ed)?|vanish(?:es|ed)?|not\s+visible|no\s+longer\s+visible|removed)\b",
    re.IGNORECASE,
)
_DIALOG_NOUN_RE = re.compile(
    r"\b(?:dialog|modal|drawer|popover|overlay|popup|sheet|alertdialog)\b",
    re.IGNORECASE,
)
_NAV_SCOPE_HINT_RE = re.compile(
    r"\b(?:nav|navigation|navbar|sidebar|breadcrumb|menu|redirect|route|url|navigate[sd]?|link)\b",
    re.IGNORECASE,
)
_INTERACTIVE_ACTION_ROLES = frozenset(
    {"button", "link", "menuitem", "tab", "checkbox", "radio", "option"}
)


def _is_dialog_close_clause(scope_lower: str) -> bool:
    """Return True when a verification clause asks to verify a dialog/overlay closes or disappears."""
    if not scope_lower:
        return False
    return bool(_DIALOG_CLOSE_VERB_RE.search(scope_lower) and _DIALOG_NOUN_RE.search(scope_lower))


def _is_static_nav_target(role: str | None, landmark_role: str | None, scope_lower: str) -> bool:
    """Reject static <nav>/navigation assertions unless the verification clause explicitly asks about navigation."""
    r_low = (role or "").strip().lower()
    lm_low = (landmark_role or "").strip().lower()
    if r_low == "navigation" or lm_low == "navigation":
        return not bool(_NAV_SCOPE_HINT_RE.search(scope_lower or ""))
    return False


def _normalize_assertion_kind(raw_kind: str | None) -> AssertionKind:
    """Normalize trace or outcome assertion names into canonical AssertionKind."""
    k = (raw_kind or "to_be_visible").strip().lower()
    mapping = {
        "to_be_visible": AssertionKind.TO_BE_VISIBLE,
        "visible": AssertionKind.TO_BE_VISIBLE,
        "not_visible": AssertionKind.NOT_TO_BE_VISIBLE,
        "not_to_be_visible": AssertionKind.NOT_TO_BE_VISIBLE,
        "hidden": AssertionKind.NOT_TO_BE_VISIBLE,
        "not_to_have_text": AssertionKind.NOT_TO_HAVE_TEXT,
        "not_text": AssertionKind.NOT_TO_HAVE_TEXT,
        "to_have_text": AssertionKind.TO_HAVE_TEXT,
        "text": AssertionKind.TO_HAVE_TEXT,
        "to_contain_text": AssertionKind.TO_CONTAIN_TEXT,
        "contain_text": AssertionKind.TO_CONTAIN_TEXT,
        "to_have_value": AssertionKind.TO_HAVE_VALUE,
        "value": AssertionKind.TO_HAVE_VALUE,
        "to_have_url": AssertionKind.TO_HAVE_URL,
        "to_have_count_min": AssertionKind.TO_HAVE_COUNT_MIN,
    }
    return mapping.get(k, AssertionKind.TO_BE_VISIBLE)


def _extract_before_after_snapshots(compact_trace: dict) -> tuple[object, object]:
    """Return (before_snapshot, after_snapshot) across both list/str and dict snapshot layouts."""
    if not isinstance(compact_trace, dict):
        return (None, None)
    actions = compact_trace.get("actions") or []
    snaps = compact_trace.get("snapshots")
    if isinstance(snaps, dict):
        before = snaps.get("before") if "before" in snaps else snaps.get("initial")
        after = snaps.get("after") if "after" in snaps else snaps.get("final")
        if before is None or after is None:
            vals = list(snaps.values())
            if before is None and vals:
                before = compact_trace.get("initial_snapshot") or vals[0]
            if after is None and vals:
                after = vals[-1]
        return (before, after)
    if isinstance(snaps, list) and snaps:
        before = compact_trace.get("initial_snapshot") or (
            actions[0].get("before_snapshot") if actions and isinstance(actions[0], dict) else snaps[0]
        )
        return (before, snaps[-1])
    before = compact_trace.get("initial_snapshot") or (
        actions[0].get("before_snapshot") if actions and isinstance(actions[0], dict) else None
    )
    after = None
    for act in reversed(actions):
        if isinstance(act, dict) and act.get("after_snapshot"):
            after = act.get("after_snapshot")
            break
    return (before, after)


def _parse_yaml_scalar_and_role_nodes(snapshot_yaml: str) -> list[dict]:
    """Parse YAML ARIA snapshot lines preserving single-character scalar text (e.g. '0' -> '1')."""
    if not snapshot_yaml or not isinstance(snapshot_yaml, str):
        return []
    nodes: list[dict] = []
    landmark_stack: list[tuple[int, str, Optional[str]]] = []
    for line in snapshot_yaml.splitlines():
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        while landmark_stack and indent <= landmark_stack[-1][0]:
            landmark_stack.pop()
        cur_lm = landmark_stack[-1][1] if landmark_stack else None
        cur_lm_name = landmark_stack[-1][2] if landmark_stack else None
        lm_m = re.match(
            r'^(\s*)-\s*(main|navigation|dialog|alertdialog|grid|menu|banner|contentinfo|region)\b(?:\s+"([^"]+)")?',
            line,
        )
        if lm_m:
            landmark_stack.append((len(lm_m.group(1)), lm_m.group(2), lm_m.group(3).strip() if lm_m.group(3) else None))
            cur_lm = lm_m.group(2)
            cur_lm_name = lm_m.group(3).strip() if lm_m.group(3) else None

        val_m = re.match(
            r'^\s*-\s*(text|generic|paragraph|heading|status|alert)(?:\s*\[(?:ref=)?([a-z0-9]+)\])?:\s*(.+)$',
            line,
        )
        if val_m:
            role = val_m.group(1)
            ref = val_m.group(2)
            val = val_m.group(3).strip().strip('"\'')
            if val and not val.startswith("http://") and not val.startswith("https://"):
                nodes.append({
                    "role": role,
                    "name": None,
                    "text": val,
                    "ref": ref,
                    "landmark_role": cur_lm,
                    "landmark_name": cur_lm_name,
                })
            continue

        elem_m = re.match(r'^\s*-\s*([a-z0-9_-]+)\s+"([^"]+)"(?:\s*\[(?:ref=)?([a-z0-9]+)\])?', line)
        if elem_m:
            role = elem_m.group(1)
            name = elem_m.group(2).strip()
            ref = elem_m.group(3)
            nodes.append({
                "role": role,
                "name": name,
                "text": name,
                "ref": ref,
                "landmark_role": cur_lm,
                "landmark_name": cur_lm_name,
            })
    return nodes


def _node_text_template(text: str) -> str:
    """Normalize digits inside a dynamic text string so 'Items: 0' and 'Items: 1' align."""
    return re.sub(r"\d[\d,.]*", "<N>", text.strip())


_STOPWORD_TEXTS = frozenset({
    "the", "a", "an", "and", "or", "of", "in", "to", "for", "on", "at", "by",
    "is", "it", "be", "as", "with", "from", "this", "that", "are", "was",
    "were", "been", "has", "have", "had", "not", "but", "if", "so", "no",
    "yes", "all", "any", "can", "will", "into", "out", "up", "new",
    "home", "docs", "components", "tasks", "search", "view", "table", "button",
    "state", "result", "page", "modal",
})


def _is_valid_text_assertion_candidate(text: str | None) -> bool:
    """Reject stopwords, punctuation-only strings, and <=2-char alpha fragments."""
    s = (text or "").strip()
    if not s or not re.search(r"[A-Za-z0-9]", s):
        return False
    if len(s) <= 2 and s.isalpha():
        return False
    if s.lower() in _STOPWORD_TEXTS:
        return False
    return True


def _is_bare_numeric_text(text: str | None) -> bool:
    s = (text or "").strip()
    return bool(s) and bool(re.fullmatch(r"[\d.,%$€£+\-]{1,6}", s))


def _extract_changed_text_deltas(compact_trace: dict, action_labels: set[str]) -> list[dict]:
    """
    Detect elements whose displayed text changed between before and after snapshots.
    Supports both structured JSON/dict snapshot trees and YAML ARIA snapshot strings.
    """
    before, after = _extract_before_after_snapshots(compact_trace)
    if before is None or after is None:
        return []

    deltas: list[dict] = []

    def _is_action_control(role: str | None, name: str | None, hint: str | None) -> bool:
        r_low = (role or "").strip().lower()
        if r_low in {"checkbox", "radio", "switch", "button", "combobox", "textbox"}:
            return True
        if r_low in _INTERACTIVE_ACTION_ROLES:
            for cand in (name, hint):
                if cand and cand.strip().lower() in action_labels:
                    return True
        return False

    # Case 1: Structured dict or list snapshots
    if isinstance(before, (dict, list)) and isinstance(after, (dict, list)):
        text_fields = ("text", "exact_text", "value", "count", "content", "title")

        def _extract_scalar_text(node: dict) -> Optional[str]:
            for tf in text_fields:
                v = node.get(tf)
                if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                    s = str(v).strip()
                    if s:
                        return s
            return None

        def _walk_pair(b_obj: object, a_obj: object, key_hint: str = "") -> None:
            if isinstance(b_obj, dict) and isinstance(a_obj, dict):
                b_txt = _extract_scalar_text(b_obj)
                a_txt = _extract_scalar_text(a_obj)
                role = (b_obj.get("role") or a_obj.get("role") or "").strip() or None
                b_name = b_obj.get("name") or b_obj.get("label") or b_obj.get("aria_label")
                a_name = a_obj.get("name") or a_obj.get("label") or a_obj.get("aria_label")
                stable_name = str(a_name).strip() if (b_name == a_name and a_name) else None
                if b_txt is not None and a_txt is not None and b_txt != a_txt:
                    if not _is_action_control(role, stable_name or b_txt, key_hint):
                        deltas.append({
                            "role": None if role in ("text", "generic", "") else role,
                            "stable_name": stable_name,
                            "label": stable_name or key_hint or role or "counter",
                            "landmark_role": a_obj.get("landmark_role") or b_obj.get("landmark_role"),
                            "landmark_name": a_obj.get("landmark_name") or b_obj.get("landmark_name"),
                            "before_text": b_txt,
                            "after_text": a_txt,
                            "key_hint": key_hint or role or "counter",
                        })
                for k, bv in b_obj.items():
                    if k in a_obj and isinstance(bv, (dict, list)) and isinstance(a_obj[k], (dict, list)):
                        _walk_pair(bv, a_obj[k], key_hint=str(k))
                    elif k in a_obj and isinstance(bv, (str, int, float)) and isinstance(a_obj[k], (str, int, float)):
                        if k not in text_fields and k not in ("role", "id", "ref", "name", "label", "aria_label"):
                            bs, as_ = str(bv).strip(), str(a_obj[k]).strip()
                            if bs and as_ and bs != as_:
                                deltas.append({
                                    "role": None,
                                    "stable_name": None,
                                    "label": k,
                                    "landmark_role": None,
                                    "landmark_name": None,
                                    "before_text": bs,
                                    "after_text": as_,
                                    "key_hint": str(k),
                                })
            elif isinstance(b_obj, list) and isinstance(a_obj, list):
                b_by_id = {
                    (x.get("id") or x.get("ref") or (x.get("role"), x.get("name"))): x
                    for x in b_obj
                    if isinstance(x, dict) and (x.get("id") or x.get("ref") or x.get("name"))
                }
                matched_indices: set[int] = set()
                for idx_a, ax in enumerate(a_obj):
                    if not isinstance(ax, dict):
                        continue
                    ident = ax.get("id") or ax.get("ref") or (ax.get("role"), ax.get("name"))
                    if ident in b_by_id:
                        matched_indices.add(idx_a)
                        _walk_pair(b_by_id[ident], ax, key_hint=key_hint)
                if len(b_obj) == len(a_obj):
                    for idx_p, (bx, ax) in enumerate(zip(b_obj, a_obj)):
                        if idx_p not in matched_indices:
                            _walk_pair(bx, ax, key_hint=key_hint)

        _walk_pair(before, after)
        return deltas

    # Case 2: YAML ARIA snapshot strings
    pre_nodes = _parse_yaml_scalar_and_role_nodes(str(before))
    post_nodes = _parse_yaml_scalar_and_role_nodes(str(after))
    if not pre_nodes or not post_nodes:
        return []

    post_by_ref = {
        (n["role"], n["ref"]): n
        for n in post_nodes
        if n.get("ref")
    }
    used_post: set[int] = set()
    for pre_n in pre_nodes:
        if pre_n.get("landmark_role") in ("navigation", "banner", "contentinfo"):
            continue
        if _is_action_control(pre_n.get("role"), pre_n.get("text"), None):
            continue
        matched_post = None
        if pre_n.get("ref") and (pre_n["role"], pre_n["ref"]) in post_by_ref:
            cand = post_by_ref[(pre_n["role"], pre_n["ref"])]
            if cand["text"] != pre_n["text"]:
                matched_post = cand
        if matched_post is not None:
            clean_role = None if pre_n["role"] in ("text", "generic", "") else pre_n["role"]
            if not (clean_role and False) and _is_bare_numeric_text(matched_post["text"]):
                continue
            deltas.append({
                "role": clean_role,
                "stable_name": None,
                "label": pre_n["role"] or "counter",
                "landmark_role": matched_post.get("landmark_role"),
                "landmark_name": matched_post.get("landmark_name"),
                "before_text": pre_n["text"],
                "after_text": matched_post["text"],
                "key_hint": pre_n["role"] or "counter",
            })

    if deltas:
        return deltas

    # Match removed pre_node -> added post_node sharing numeric-normalized template or same landmark/role slot
    pre_texts = {(n["landmark_role"], n["role"], n["text"]) for n in pre_nodes}
    post_texts = {(n["landmark_role"], n["role"], n["text"]) for n in post_nodes}
    removed_pre = [
        n for n in pre_nodes
        if (n["landmark_role"], n["role"], n["text"]) not in post_texts
        and n.get("landmark_role") not in ("navigation", "banner", "contentinfo")
        and not _is_action_control(n.get("role"), n.get("text"), None)
    ]
    added_post = [
        (i, n) for i, n in enumerate(post_nodes)
        if (n["landmark_role"], n["role"], n["text"]) not in pre_texts
        and n.get("landmark_role") not in ("navigation", "banner", "contentinfo")
        and not _is_action_control(n.get("role"), n.get("text"), None)
    ]
    for pre_n in removed_pre:
        pre_tmpl = _node_text_template(pre_n["text"])
        for i, post_n in added_post:
            if i in used_post:
                continue
            if pre_n["role"] == post_n["role"] and pre_n["landmark_role"] == post_n["landmark_role"]:
                if pre_tmpl == _node_text_template(post_n["text"]) or (len(removed_pre) == 1 and len(added_post) == 1):
                    used_post.add(i)
                    clean_role = None if pre_n["role"] in ("text", "generic", "") else pre_n["role"]
                    if _is_bare_numeric_text(post_n["text"]):
                        break
                    deltas.append({
                        "role": clean_role,
                        "stable_name": None,
                        "label": pre_n["role"] or "counter",
                        "landmark_role": post_n.get("landmark_role"),
                        "landmark_name": post_n.get("landmark_name"),
                        "before_text": pre_n["text"],
                        "after_text": post_n["text"],
                        "key_hint": pre_n["role"] or "counter",
                    })
                    break
    return deltas


def _extract_before_after_urls(compact_trace: dict, base_url: str) -> tuple[str, str]:
    """Extract (before_url, after_url) from trace snapshots or fall back to base_url."""
    before, after = _extract_before_after_snapshots(compact_trace)
    def _url_from_snap(snap: object) -> str:
        if isinstance(snap, str):
            m = re.search(r"-\s*Page URL:\s*(https?://\S+)", snap)
            if m:
                return m.group(1).strip()
        return ""
    b_url = _url_from_snap(before) or base_url
    a_url = _url_from_snap(after) or base_url
    return (b_url, a_url)


def _find_all_observed_dialogs(compact_trace: dict) -> list[dict]:
    """Find any dialog/alertdialog nodes observed across any snapshot in the trace."""
    found: list[dict] = []
    seen: set[tuple[str, str]] = set()
    snaps = compact_trace.get("snapshots") if isinstance(compact_trace, dict) else None
    snap_values: list[str] = []
    if isinstance(snaps, dict):
        snap_values = [str(v) for v in snaps.values() if v]
    elif isinstance(snaps, list):
        snap_values = [str(v) for v in snaps if v]
    for s in snap_values:
        for n in parse_snapshot_nodes(s):
            if n.get("role") in ("dialog", "alertdialog") and n.get("name"):
                key = (n["role"], n["name"])
                if key not in seen:
                    seen.add(key)
                    found.append({"role": n["role"], "name": n["name"]})
    return found


def _find_disappeared_dialogs(compact_trace: dict, actions: list) -> list[dict]:
    """Find dialog/alertdialog/overlay nodes present before actions that disappeared afterwards."""
    before, after = _extract_before_after_snapshots(compact_trace)
    found: list[dict] = []
    seen: set[tuple[str, str]] = set()

    if before and after and isinstance(before, str) and isinstance(after, str):
        pre_nodes = parse_snapshot_nodes(before)
        post_nodes = parse_snapshot_nodes(after)
        post_dialogs = {
            (n.get("role"), n.get("name"))
            for n in post_nodes
            if n.get("role") in ("dialog", "alertdialog")
        }
        for n in pre_nodes:
            if n.get("role") in ("dialog", "alertdialog") and n.get("name"):
                key = (n["role"], n["name"])
                if key not in post_dialogs and key not in seen:
                    seen.add(key)
                    found.append({"role": n["role"], "name": n["name"]})

    # Also check dialog landmark on closing/dismissing actions if absent in post_nodes
    post_str = str(after or "")
    post_nodes = parse_snapshot_nodes(post_str) if post_str else []
    post_dialog_keys = {(n.get("role"), n.get("name")) for n in post_nodes if n.get("role") in ("dialog", "alertdialog")}
    for act in actions:
        if not isinstance(act, dict):
            continue
        tgt = act.get("target") or {}
        lm = tgt.get("landmark")
        if isinstance(lm, dict) and lm.get("role") in ("dialog", "alertdialog") and lm.get("name"):
            key = (lm["role"], lm["name"])
            if key not in post_dialog_keys and key not in seen:
                act_name = (tgt.get("name") or "").lower()
                if any(w in act_name for w in ("close", "dismiss", "cancel", "done", "ok", "confirm")):
                    seen.add(key)
                    found.append({"role": lm["role"], "name": lm["name"]})
    return found


def _resolve_gridcell_container(
    target: dict,
    snapshot_records: list[tuple[str, str, str, str]],
) -> Optional[ContainerScopeIR]:
    """Scope gridcell targets to an enclosing active dialog or grid container."""
    raw_name = (target.get("name") or "").strip()

    # 1. Explicit target landmark
    lm = target.get("landmark")
    if isinstance(lm, dict) and lm.get("role") in ("dialog", "alertdialog", "grid", "table", "region"):
        lm_name = (lm.get("name") or "").strip() or None
        if lm_name:
            return ContainerScopeIR(role=lm["role"], match_mode=MatchMode.EXACT, name=lm_name)
        return ContainerScopeIR(role=lm["role"], match_mode=MatchMode.NONE)

    # 2. Explicit target container dict / container_role
    c_dict = target.get("container") if isinstance(target.get("container"), dict) else {}
    c_role = (target.get("container_role") or c_dict.get("role") or "").strip()
    c_name = (c_dict.get("name") or target.get("container_name") or c_dict.get("anchor") or target.get("container_anchor_text") or "").strip()
    if c_role in ("dialog", "alertdialog", "grid"):
        if c_name:
            return ContainerScopeIR(role=c_role, match_mode=MatchMode.EXACT, name=c_name)
        return ContainerScopeIR(role=c_role, match_mode=MatchMode.NONE)

    # 3. Trace-level context (active_dialog / grid_container)
    trace_ctx = target.get("_trace_context")
    if isinstance(trace_ctx, dict):
        active_dialog = trace_ctx.get("active_dialog") or trace_ctx.get("dialog")
        if isinstance(active_dialog, str) and active_dialog.strip():
            return ContainerScopeIR(role="dialog", match_mode=MatchMode.EXACT, name=active_dialog.strip())
        grid_container = trace_ctx.get("grid_container") or trace_ctx.get("grid")
        if isinstance(grid_container, str) and grid_container.strip():
            return ContainerScopeIR(role="grid", match_mode=MatchMode.EXACT, name=grid_container.strip())

    # 4. Snapshot role records ancestry
    for rec in snapshot_records:
        if len(rec) >= 4 and rec[0] == "gridcell" and rec[1] == raw_name and rec[2] in ("dialog", "alertdialog", "grid"):
            if rec[3]:
                return ContainerScopeIR(role=rec[2], match_mode=MatchMode.EXACT, name=rec[3])
            return ContainerScopeIR(role=rec[2], match_mode=MatchMode.NONE)

    # 5. Snapshot YAML ancestry in evidence context
    ev_ctx = target.get("_evidence_context") or {}
    all_snaps = ev_ctx.get("all_snapshots") or ""
    if all_snaps:
        for n in parse_snapshot_nodes(str(all_snaps)):
            if n.get("role") == "gridcell" and n.get("name") == raw_name and n.get("landmark_role") in ("dialog", "alertdialog", "grid"):
                if n.get("landmark_name"):
                    return ContainerScopeIR(role=n["landmark_role"], match_mode=MatchMode.EXACT, name=n["landmark_name"])
                return ContainerScopeIR(role=n["landmark_role"], match_mode=MatchMode.NONE)

    return None





def compile_trace_to_test_plan_ir(
    module_name: str,
    class_name: str,
    test_title: str,
    compact_trace: dict,
    workflow_outcomes: list | None = None,
    base_url: str = "/",
    ablation_feedback: AblationHardeningContext | None = None,
    storage_state_path: str | None = None,
    setup_boundary_steps: int = 0,
) -> TestPlanIR:

    from schemas.test_plan_ir import (

        ActionKind,
        ActionStepIR,
        AssertionIR,
        AssertionKind,
        IRCompilationError,
        PomMethodIR,
        ProvenanceTag,
        SpecCallIR,
        TestPlanIR,

    )



    clean_module = re.sub(r"[^a-z0-9_]+", "_", module_name.lower()).strip("_") or "module"

    if not clean_module[0].isalpha():

        clean_module = "m_" + clean_module



    pom_class = class_name if class_name.endswith("Page") else f"{class_name}Page"

    pom_class = pom_class[0].upper() + pom_class[1:]

    pom_instance = pom_class[0].lower() + pom_class[1:]



    locators: list[LocatorChainIR] = []

    used_prop_names: set[str] = set()

    raw_action_steps: list[ActionStepIR] = []

    locator_by_target_key: dict[str, str] = {}



    actions = (compact_trace.get("actions") or []) if isinstance(compact_trace, dict) else []
    trace_ctx = compact_trace.get("context") if isinstance(compact_trace, dict) and isinstance(compact_trace.get("context"), dict) else None
    snaps_val = compact_trace.get("snapshots") if isinstance(compact_trace, dict) else None
    snap_entries = list(snaps_val.values()) if isinstance(snaps_val, dict) else (snaps_val or [])

    all_snapshots = "\n".join(
        [
            str(a.get("before_snapshot") or "") + "\n" + str(a.get("after_snapshot") or "")
            for a in actions if isinstance(a, dict)
        ] + [
            str(s) for s in snap_entries
        ] + [
            str(compact_trace.get("initial_snapshot") or "")
        ]
    )
    all_intent = " ".join(
        [
            test_title or "",
            str(compact_trace.get("user_intent") or "")
        ] + [
            str((a.get("action") if isinstance(a.get("action"), dict) else {}).get("intent_quote") or "") + " " +
            str(a.get("intent_quote") or "") + " " +
            str((a.get("action") if isinstance(a.get("action"), dict) else {}).get("reason") or "") + " " +
            str(a.get("reason") or "")
            for a in actions if isinstance(a, dict)
        ] + [
            str(o.get("requested") or "") + " " + str(o.get("description") or "")
            for o in (workflow_outcomes or []) if isinstance(o, dict)
        ]
    )
    evidence_ctx = {
        "all_snapshots": all_snapshots,
        "all_intent": all_intent,
    }

    idx = 1
    interacted_targets: set[tuple[str, str]] = set()

    for act in actions:

        raw_act_type_pre = act.get("action", "click")
        if isinstance(raw_act_type_pre, dict):
            raw_act_type_pre = raw_act_type_pre.get("action", "click")
        act_type_pre = (raw_act_type_pre or "click").strip().lower()

        tgt = act.get("target") or {}
        if "_evidence_context" not in tgt:
            tgt["_evidence_context"] = evidence_ctx
        if trace_ctx is not None and "_trace_context" not in tgt:
            tgt["_trace_context"] = trace_ctx

        role = (tgt.get("role") or "").strip()

        raw_name = (tgt.get("name") or "").strip()
        if act_type_pre in ("handle_dialog", "reload", "stop", "navigate"):
            prop_name = ""
        else:
            if role or raw_name:
                interacted_targets.add((role.lower(), raw_name.lower()))

            prop_key = f"{role}:{raw_name}:{tgt.get('container_anchor_text', '')}:{tgt.get('captured_locator', '')}:{tgt.get('playwright_locator', '')}"

            if prop_key in locator_by_target_key:
                prop_name = locator_by_target_key[prop_key]
            else:
                _c_obj = tgt.get("container") if isinstance(tgt.get("container"), dict) else {}
                _prop_label = raw_name
                if not _prop_label or _prop_label.lower() == role.lower():
                    _prop_label = str(tgt.get("container_anchor_text") or _c_obj.get("anchor") or "").strip()
                base_prop = make_property_name(role, _prop_label, idx)
                prop_name = base_prop
                dup_c = 2
                while prop_name in used_prop_names:
                    prop_name = f"{base_prop}{dup_c}"
                    dup_c += 1
                used_prop_names.add(prop_name)
                locator_by_target_key[prop_key] = prop_name

                records = tgt.get("snapshot_role_records") or []
                loc_ir = build_locator_chain_ir(prop_name, tgt, records)
                locators.append(loc_ir)
                idx += 1



        from schemas.test_plan_ir import ALLOWED_TRACE_KEYS

        # Strict Fail-Loud Contract: Check for unmapped non-empty action flags
        unmapped_flags = [
            k for k, v in act.items()
            if k not in ALLOWED_TRACE_KEYS and v not in (None, False, "", [], {})
        ]
        if isinstance(act.get("action"), dict):
            unmapped_flags.extend([
                k for k, v in act["action"].items()
                if k not in ALLOWED_TRACE_KEYS and v not in (None, False, "", [], {})
            ])
        if unmapped_flags:
            raise IRCompilationError(
                f"Unmapped action flag(s) in action {act.get('action')!r}: {sorted(set(unmapped_flags))}"
            )

        raw_act_type = act.get("action", "click")
        if isinstance(raw_act_type, dict):
            raw_act_type = raw_act_type.get("action", "click")
        action_type = (raw_act_type or "click").strip().lower()

        if action_type in ("stop", "reload", "navigate"):
            continue

        if action_type == "click":
            _click_role = ActionRole.BUSINESS_MUTATION
            _b_url_act = str(act.get("before_url") or "")
            _a_url_act = str(act.get("after_url") or "")
            _tgt_r_low = str((act.get("target") or {}).get("role") or "").strip().lower()
            _tgt_n_str = str((act.get("target") or {}).get("name") or "").strip()
            if (
                _tgt_r_low in ("link", "tab")
                and _b_url_act
                and _a_url_act
                and _a_url_act != _b_url_act
                and not re.search(
                    r"(?:add|delete|remove|toggle|submit|finish|checkout|save|create|confirm|clear|buy|order)",
                    _tgt_n_str,
                    re.I,
                )
            ):
                _click_role = ActionRole.NAVIGATION
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.CLICK,
                    target_property=prop_name,
                    action_role=_click_role,
                )
            )
        elif action_type == "dblclick":
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.DBLCLICK,
                    target_property=prop_name,
                )
            )
        elif action_type == "hover":
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.HOVER,
                    target_property=prop_name,
                )
            )
        elif action_type in ("type", "fill"):
            test_val = act.get("value") or act.get("text") or (act.get("action", {}).get("text") if isinstance(act.get("action"), dict) else "") or ""
            is_slowly = bool(act.get("slowly") or (act.get("action", {}).get("slowly") if isinstance(act.get("action"), dict) else False))
            tgt_attrs = tgt.get("attributes") if isinstance(tgt.get("attributes"), dict) else {}
            is_contenteditable = bool(
                act.get("contenteditable")
                or act.get("is_contenteditable")
                or tgt.get("contenteditable")
                or tgt.get("is_contenteditable")
                or tgt_attrs.get("contenteditable") in ("true", "", True)
            )
            step_kind = ActionKind.PRESS_SEQUENTIALLY if (is_slowly or is_contenteditable) else ActionKind.FILL
            tgt_role = str(tgt.get("role") or "").strip().lower()
            is_submit = bool(act.get("submit") or (act.get("action", {}).get("submit") if isinstance(act.get("action"), dict) else False))

            if is_contenteditable or (tgt_role == "combobox" and is_submit and not is_slowly):
                if not (raw_action_steps and raw_action_steps[-1].kind == ActionKind.CLICK and raw_action_steps[-1].target_property == prop_name):
                    raw_action_steps.append(
                        ActionStepIR(
                            kind=ActionKind.CLICK,
                            target_property=prop_name,
                        )
                    )

            # Avoid redundant duplicate fills on the same target with the same value
            if not (raw_action_steps and raw_action_steps[-1].kind in (ActionKind.FILL, ActionKind.PRESS_SEQUENTIALLY) and raw_action_steps[-1].target_property == prop_name and raw_action_steps[-1].default_test_value == test_val):
                raw_action_steps.append(
                    ActionStepIR(
                        kind=step_kind,
                        target_property=prop_name,
                        default_test_value=test_val,
                    )
                )

            is_submit = bool(act.get("submit") or (act.get("action", {}).get("submit") if isinstance(act.get("action"), dict) else False))
            if is_submit:
                raw_action_steps.append(
                    ActionStepIR(
                        kind=ActionKind.PRESS,
                        target_property=prop_name,
                        key_name="Enter",
                    )
                )
        elif action_type in ("press", "press_key"):
            key = act.get("key") or act.get("key_name") or act.get("key_code") or (act.get("action", {}).get("key") if isinstance(act.get("action"), dict) else None) or "Enter"
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.PRESS,
                    target_property=prop_name,
                    key_name=key,
                )
            )
        elif action_type in ("select", "select_option"):
            opt_val = act.get("option_value") or act.get("value") or (act.get("action", {}).get("option_value") if isinstance(act.get("action"), dict) else "") or ""
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.SELECT_OPTION,
                    target_property=prop_name,
                    default_test_value=opt_val,
                )
            )
        elif action_type == "check":
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.CHECK,
                    target_property=prop_name,
                )
            )
        elif action_type == "uncheck":
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.UNCHECK,
                    target_property=prop_name,
                )
            )
        elif action_type in ("file_upload", "set_input_files"):
            raw_files = act.get("files") or act.get("paths") or act.get("value") or []
            files_list = [raw_files] if isinstance(raw_files, str) else list(raw_files)
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.SET_INPUT_FILES,
                    target_property=prop_name,
                    files=files_list,
                    default_test_value=files_list[0] if files_list else "",
                )
            )
        elif action_type == "handle_dialog":
            dialog_act = act.get("dialog_action", "accept")
            prompt_text = act.get("prompt_text")
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.HANDLE_DIALOG,
                    target_property=prop_name,
                    dialog_action=dialog_act,
                    dialog_prompt_text=prompt_text,
                )
            )
        elif action_type in ("drag", "drag_and_drop", "drag_to"):
            dest_tgt = (
                act.get("destination")
                or act.get("destination_target")
                or act.get("to_target")
                or act.get("target_destination")
                or (act.get("action", {}).get("destination") if isinstance(act.get("action"), dict) else None)
            )
            if not isinstance(dest_tgt, dict) or not (dest_tgt.get("role") or dest_tgt.get("name") or dest_tgt.get("selector") or dest_tgt.get("playwright_locator")):
                raise IRCompilationError("drag_and_drop requires a valid destination target")
            dest_copy = dict(dest_tgt)
            if "_evidence_context" not in dest_copy:
                dest_copy["_evidence_context"] = evidence_ctx
            if trace_ctx is not None and "_trace_context" not in dest_copy:
                dest_copy["_trace_context"] = trace_ctx
            d_role = (dest_copy.get("role") or "").strip()
            d_name = (dest_copy.get("name") or "").strip()
            d_key = f"{d_role}:{d_name}:{dest_copy.get('container_anchor_text', '')}:{dest_copy.get('playwright_locator', '')}"
            if d_key in locator_by_target_key:
                dest_prop = locator_by_target_key[d_key]
            else:
                base_dest = make_property_name(d_role or "region", d_name or "destination", idx)
                dest_prop = base_dest
                dup_c = 2
                while dest_prop in used_prop_names:
                    dest_prop = f"{base_dest}{dup_c}"
                    dup_c += 1
                used_prop_names.add(dest_prop)
                locator_by_target_key[d_key] = dest_prop
                locators.append(build_locator_chain_ir(dest_prop, dest_copy, dest_copy.get("snapshot_role_records") or []))
                idx += 1
            raw_action_steps.append(
                ActionStepIR(
                    kind=ActionKind.DRAG_TO,
                    target_property=prop_name,
                    destination_property=dest_prop,
                )
            )
        else:
            raise IRCompilationError(f"Unmapped MCP action type: {action_type!r}")

    # Hoist HANDLE_DIALOG before its triggering action:
    # In Playwright, dialog listeners (page.once("dialog", ...)) must be attached BEFORE
    # the user action (click/dblclick) that triggers the modal dialog.
    hoisted_action_steps: list[ActionStepIR] = []
    for step in raw_action_steps:
        if step.kind == ActionKind.HANDLE_DIALOG:
            # Find the triggering click/dblclick immediately preceding any already-hoisted dialog steps
            insert_at = len(hoisted_action_steps)
            while insert_at > 0 and hoisted_action_steps[insert_at - 1].kind == ActionKind.HANDLE_DIALOG:
                insert_at -= 1
            if insert_at > 0 and hoisted_action_steps[insert_at - 1].kind in (ActionKind.CLICK, ActionKind.DBLCLICK):
                hoisted_action_steps.insert(insert_at - 1, step)
            else:
                hoisted_action_steps.append(step)
        else:
            hoisted_action_steps.append(step)

    # Reorder submit/confirm clicks to execute AFTER input fills within the same form/frame
    def is_submit_step(step: ActionStepIR) -> bool:
        if step.kind != ActionKind.CLICK:
            return False
        name_l = step.target_property.lower()
        return any(kw in name_l for kw in ("confirm", "submit", "apply", "save", "signin", "login"))

    action_steps: list[ActionStepIR] = []
    pending_submits: list[ActionStepIR] = []
    for step in hoisted_action_steps:

        if is_submit_step(step):

            pending_submits.append(step)

        elif step.kind in (ActionKind.FILL, ActionKind.PRESS_SEQUENTIALLY, ActionKind.SELECT_OPTION, ActionKind.CHECK, ActionKind.UNCHECK, ActionKind.SET_INPUT_FILES):

            action_steps.append(step)

            if pending_submits:

                action_steps.extend(pending_submits)

                pending_submits.clear()

        else:

            if pending_submits:

                action_steps.extend(pending_submits)

                pending_submits.clear()

            action_steps.append(step)

    if pending_submits:

        action_steps.extend(pending_submits)

    # Tag leading login-setup prefix as ActionRole.LOGIN_SETUP when trailing workflow steps exist
    if len(action_steps) >= 3:
        _saw_cred = False
        _login_end = 0
        for _li, _lst in enumerate(action_steps):
            _lprop = (_lst.target_property or "").lower()
            if _lst.kind in (ActionKind.FILL, ActionKind.PRESS_SEQUENTIALLY) and re.search(
                r"(?:user(?:name)?|email|login|pass(?:word|code)?|pin)", _lprop, re.I
            ):
                _saw_cred = True
            elif (
                _saw_cred
                and _lst.kind in (ActionKind.CLICK, ActionKind.PRESS)
                and re.search(r"(?:login|log_?in|sign_?in|auth(?:enticate)?)", _lprop, re.I)
            ):
                if _li + 1 < len(action_steps):
                    _login_end = _li + 1
                break
            elif _saw_cred and _lst.kind not in (ActionKind.FILL, ActionKind.PRESS_SEQUENTIALLY, ActionKind.HANDLE_DIALOG):
                break
        if _login_end > 0:
            for _li in range(_login_end):
                if action_steps[_li].action_role != ActionRole.SCAFFOLDING:
                    action_steps[_li].action_role = ActionRole.LOGIN_SETUP



    methods: list[PomMethodIR] = []

    if action_steps:

        methods.append(

            PomMethodIR(

                method_name="executeWorkflow",

                params=[],

                steps=action_steps,

            )

        )

    else:

        # Fallback method if actions was empty

        if locators:

            methods.append(

                PomMethodIR(

                    method_name="interact",

                    params=[],

                    steps=[ActionStepIR(kind=ActionKind.CLICK, target_property=locators[0].property_name)],

                )

            )

        else:
            methods.append(
                PomMethodIR(
                    method_name="interact",
                    params=[],
                    steps=[],
                )
            )



    spec_flow: list[SpecCallIR] = [

        SpecCallIR(step_type="goto", url_path=base_url),

    ]

    if action_steps:

        spec_flow.append(

            SpecCallIR(step_type="pom_call", pom_method="executeWorkflow"),

        )



    # Compile assertions

    assertion_added = False

    obs_idx = 1

    clicked_props = {
        s.target_property for s in action_steps
        if s.kind in (ActionKind.CLICK, ActionKind.DBLCLICK)
    }
    loc_lookup = {l.property_name: l for l in locators}

    def _allocate_locator_for_target(tgt_dict: dict, default_role_hint: str = "element") -> str:
        nonlocal idx
        t_role = (tgt_dict.get("role") or "").strip()
        t_name = (tgt_dict.get("name") or "").strip()
        p_key = f"{t_role}:{t_name}:{tgt_dict.get('container_anchor_text', '')}:{tgt_dict.get('playwright_locator', '')}"
        if p_key in locator_by_target_key:
            return locator_by_target_key[p_key]
        tgt_copy = dict(tgt_dict)
        tgt_copy.setdefault("_evidence_context", evidence_ctx)
        if trace_ctx is not None:
            tgt_copy.setdefault("_trace_context", trace_ctx)
        base_prop = make_property_name(t_role or default_role_hint, t_name or default_role_hint, idx)
        p_name = base_prop
        dup_c = 2
        while p_name in used_prop_names:
            p_name = f"{base_prop}{dup_c}"
            dup_c += 1
        used_prop_names.add(p_name)
        locator_by_target_key[p_key] = p_name
        locators.append(build_locator_chain_ir(p_name, tgt_copy, tgt_copy.get("snapshot_role_records") or []))
        loc_lookup[p_name] = locators[-1]
        idx += 1
        return p_name

    # Explicit trace-level assertions (e.g. closing dialog not_visible, rejecting vacuous/static nav assertions)
    explicit_assertions = (compact_trace.get("assertions") or []) if isinstance(compact_trace, dict) else []
    rejected_explicit_assertions = 0
    for exp_a in explicit_assertions:
        if not isinstance(exp_a, dict):
            continue
        a_tgt = exp_a.get("target") or {}
        a_role = (a_tgt.get("role") or "").strip()
        a_name = (a_tgt.get("name") or "").strip()
        a_lm = a_tgt.get("landmark") if isinstance(a_tgt.get("landmark"), dict) else {}
        a_kind = _normalize_assertion_kind(exp_a.get("assertion") or exp_a.get("kind"))

        is_vacuous = (
            a_kind == AssertionKind.TO_BE_VISIBLE
            and (a_role.lower(), a_name.lower()) in interacted_targets
        )
        is_static_nav = _is_static_nav_target(a_role, a_lm.get("role"), all_intent.lower())
        if is_vacuous or is_static_nav:
            rejected_explicit_assertions += 1
            continue

        a_prop = _allocate_locator_for_target(a_tgt, default_role_hint=a_role or "element")
        a_desc = exp_a.get("description") or f"Verify {a_name or a_role or a_prop} {a_kind.value}"
        spec_flow.append(
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id=f"O{obs_idx}",
                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                    description=a_desc,
                    kind=a_kind,
                    target_property=a_prop,
                    expected_value=exp_a.get("expected_value") or exp_a.get("value"),
                ),
            )
        )
        obs_idx += 1
        assertion_added = True

    # Check outcomes

    for outcome in (workflow_outcomes or []):

        if not isinstance(outcome, dict):

            continue

        req_id = outcome.get("outcome_id") or outcome.get("id") or f"O{obs_idx}"

        obs_idx += 1

        kind_str = outcome.get("kind", "to_be_visible")
        a_kind = _normalize_assertion_kind(kind_str)

        desc = outcome.get("description") or f"Verify requirement {req_id}"

        target_prop = outcome.get("target_property")

        if target_prop and target_prop in loc_lookup:
            t_loc = loc_lookup[target_prop]
            is_vacuous = a_kind == AssertionKind.TO_BE_VISIBLE and target_prop in clicked_props
            is_static_nav = _is_static_nav_target(
                t_loc.role,
                t_loc.container.role if t_loc.container else None,
                (outcome.get("requested") or desc).lower(),
            )
            if is_vacuous or is_static_nav:
                rejected_explicit_assertions += 1
                continue

            spec_flow.append(

                SpecCallIR(

                    step_type="assertion",

                    assertion=AssertionIR(

                        obligation_id=req_id if re.match(r"^O\d+$", req_id) else f"O{obs_idx}",

                        provenance=ProvenanceTag.EXPLICIT_INTENT,

                        description=desc,

                        kind=a_kind,

                        target_property=target_prop,

                        expected_value=outcome.get("expected_value"),

                    ),

                )

            )

            assertion_added = True



    # If no outcome assertions or only URL, ensure we have both URL transition and meaningful DOM state assertion

    from urllib.parse import urlparse

    last_action = actions[-1] if actions else {}

    after_url = last_action.get("after_url")

    before_url = last_action.get("before_url")

    if after_url and after_url != before_url:
        parsed = urlparse(after_url)
        before_parsed = urlparse(before_url or "")
        route_path = parsed.path or "/"
        route_target = route_path
        if parsed.query and parsed.query != before_parsed.query and len(parsed.query) <= 80 and not re.search(r"(?:token|session|csrf|auth|sig)=", parsed.query, re.I):
            route_target = f"{route_path}?{parsed.query}"
        spec_flow.append(
            SpecCallIR(
                step_type="assertion",
                assertion=AssertionIR(
                    obligation_id=f"O{obs_idx}",
                    provenance=ProvenanceTag.STATE_TRANSITION,
                    description=f"Verify navigated to {route_target}",
                    kind=AssertionKind.TO_HAVE_URL,
                    expected_regex_pattern=re.escape(route_target),
                    expected_regex_flags="i",
                ),
            )
        )

        obs_idx += 1

        assertion_added = True



    causal_candidates = compute_causal_deltas(compact_trace)

    observed_nodes_map = {c.node_id: c for c in causal_candidates}



    if locators and (not assertion_added or not any(c.assertion and c.assertion.kind != AssertionKind.TO_HAVE_URL for c in spec_flow)):

        verified_phrase_added = False

        observed_texts = extract_observed_dom_texts(compact_trace)



        # Collect action targets and their base names to avoid capturing action inputs as verification outcomes
        action_labels = set()
        for act in actions:
            if isinstance(act, dict):
                tgt = act.get("target") or {}
                nm = tgt.get("name") or ""
                if nm:
                    action_labels.add(nm.lower())
                clean_nm, _, _ = separate_accessible_name_and_shortcut(nm)
                if clean_nm:
                    action_labels.add(clean_nm.lower())
                base_nm, _ = strip_counter_badge(nm)
                if base_nm:
                    action_labels.add(base_nm.lower())

        from collections import Counter
        snaps_raw = compact_trace.get("snapshots") or []
        if isinstance(snaps_raw, dict):
            snaps_list = [s for s in snaps_raw.values() if isinstance(s, str)]
        elif isinstance(snaps_raw, list):
            snaps_list = [s for s in snaps_raw if isinstance(s, str)]
        else:
            snaps_list = []
        initial_snap = compact_trace.get("initial_snapshot") or (snaps_list[0] if snaps_list else (actions[0].get("before_snapshot") if actions else ""))
        final_snap = snaps_list[-1] if snaps_list else (actions[-1].get("after_snapshot") or actions[-1].get("before_snapshot") if actions else "")
        delta_oracle = SnapshotDeltaOracle(str(initial_snap or ""), str(final_snap or ""))
        pre_nodes_for_rollup = parse_snapshot_nodes(str(initial_snap or ""))
        pre_ancestor_child: dict[tuple[str, str], str] = {
            (n["ancestor_role"], n["ancestor_name"]): n["exact_text"]
            for n in pre_nodes_for_rollup
            if n.get("kind") == "text" and n.get("ancestor_role") and n.get("ancestor_name") and n.get("exact_text")
        }
        post_nodes = parse_snapshot_nodes(str(final_snap or ""))
        cardinality_map = Counter(
            (n.get("landmark_role"), n.get("role"), n.get("name"))
            for n in post_nodes
        )
        changed_text_deltas = _extract_changed_text_deltas(compact_trace, action_labels)
        disappeared_dialogs = _find_disappeared_dialogs(compact_trace, actions)

        for outcome in (workflow_outcomes or []):
            if not isinstance(outcome, dict):
                continue
            req_str = outcome.get("requested") or outcome.get("description") or ""

            # Isolate the verification clause (after verify/assert/confirm/ensure/validate, or check when not an action verb)
            v_matches = list(re.finditer(r'\b(?:verify|assert|confirm|ensure|validate)\b', req_str, re.I))
            if not v_matches:
                v_matches = list(re.finditer(r'\bcheck(?!\s+(?:the\s+)?(?:\'[^\']+\'|"[^"]+"|\w+)?\s*(?:checkbox|box|radio|button|input|option))\b', req_str, re.I))
            if v_matches:
                target_scope = req_str[v_matches[-1].end():].strip()
            else:
                target_scope = req_str
            scope_lower = target_scope.lower()

            # Closing/disappearing dialog or overlay clause -> emit .not.toBeVisible() on dialog locator
            if _is_dialog_close_clause(scope_lower):
                target_dialogs = disappeared_dialogs or _find_all_observed_dialogs(compact_trace)
                if target_dialogs:
                    for dlg in target_dialogs:
                        dlg_prop = _allocate_locator_for_target(
                            {"role": dlg["role"], "name": dlg["name"]},
                            default_role_hint=dlg["role"],
                        )
                        # If the workflow explicitly asks to press Escape and no Escape press was recorded, add it to executeWorkflow()
                        if (
                            re.search(r"\bpress\s+escape\b", req_str, re.I)
                            and not any(
                                a.kind == ActionKind.PRESS and (a.key_name or "").lower() == "escape"
                                for a in action_steps
                            )
                        ):
                            action_steps.append(
                                ActionStepIR(
                                    kind=ActionKind.PRESS,
                                    target_property=dlg_prop,
                                    key_name="Escape",
                                )
                            )
                        oid = outcome.get("outcome_id") or outcome.get("id") or f"O{obs_idx}"
                        spec_flow.append(
                            SpecCallIR(
                                step_type="assertion",
                                assertion=AssertionIR(
                                    obligation_id=oid if re.match(r"^O\d+$", str(oid)) else f"O{obs_idx}",
                                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                                    description=f"Verify {dlg['name']} {dlg['role']} is not visible",
                                    kind=AssertionKind.NOT_TO_BE_VISIBLE,
                                    target_property=dlg_prop,
                                ),
                            )
                        )
                        assertion_added = True
                        obs_idx += 1
                        verified_phrase_added = True
                    if verified_phrase_added:
                        continue

            # Native <select> / dropdown verification clause -> emit toHaveValue on the select locator
            if re.search(r"\b(?:selected|dropdown|option)\b", scope_lower):
                select_steps = [a for a in action_steps if a.kind == ActionKind.SELECT_OPTION and a.default_test_value]
                if select_steps:
                    oid = outcome.get("outcome_id") or outcome.get("id") or f"O{obs_idx}"
                    _raw_select_acts = [
                        a for a in actions
                        if isinstance(a, dict)
                        and (
                            (isinstance(a.get("action"), dict) and a["action"].get("action") == "select")
                            or a.get("action") == "select"
                        )
                    ]
                    for _s_idx, sel_step in enumerate(select_steps):
                        _expected_dom_val = sel_step.default_test_value
                        _raw_sa = _raw_select_acts[_s_idx] if _s_idx < len(_raw_select_acts) else (_raw_select_acts[-1] if _raw_select_acts else None)
                        if isinstance(_raw_sa, dict):
                            _sa_before_cs = _raw_sa.get("before_control_states") or []
                            _sa_after_cs = _raw_sa.get("after_control_states") or []
                            _sa_b_by_key = {
                                str(c.get("key") or ""): c
                                for c in _sa_before_cs
                                if isinstance(c, dict) and c.get("key")
                            }
                            _resolved_from_cs = None
                            for _ac in _sa_after_cs:
                                if not isinstance(_ac, dict) or _ac.get("role") not in ("combobox", "listbox"):
                                    continue
                                _dv = str(_ac.get("dom_value") or "").strip()
                                _sl = str(_ac.get("selected_label") or "").strip()
                                _bc = _sa_b_by_key.get(str(_ac.get("key") or "")) or {}
                                _bdv = str(_bc.get("dom_value") or "").strip()
                                if _dv and (
                                    (_sl and _sl.lower() == str(sel_step.default_test_value).strip().lower())
                                    or _dv == str(sel_step.default_test_value).strip()
                                    or (_dv != _bdv)
                                ):
                                    _resolved_from_cs = _dv
                                    break
                            if _resolved_from_cs:
                                _expected_dom_val = _resolved_from_cs
                            else:
                                _sa_bv = _raw_sa.get("before_input_values") or {}
                                _sa_av = _raw_sa.get("after_input_values") or {}
                                if isinstance(_sa_bv, dict) and isinstance(_sa_av, dict):
                                    for _k, _nv in _sa_av.items():
                                        _nvs = str(_nv or "").strip()
                                        if _nvs and _nvs != str(_sa_bv.get(_k, "") or "").strip():
                                            _expected_dom_val = _nvs
                                            break
                        spec_flow.append(
                            SpecCallIR(
                                step_type="assertion",
                                assertion=AssertionIR(
                                    obligation_id=oid if re.match(r"^O\d+$", str(oid)) else f"O{obs_idx}",
                                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                                    description=f"Verify selected option value {_expected_dom_val!r}",
                                    kind=AssertionKind.TO_HAVE_VALUE,
                                    target_property=sel_step.target_property,
                                    expected_value=_expected_dom_val,
                                ),
                            )
                        )
                        assertion_added = True
                        obs_idx += 1
                        verified_phrase_added = True
                    if verified_phrase_added:
                        continue

            # Dynamic counter / filter / results update clause -> prefer not.toHaveText(before_text) when available
            if (
                changed_text_deltas
                and re.search(r"\b(?:count|counts|results?|updat\w+|chang\w+|filter\w*|value|badge|shows?|displays?|total)\b", scope_lower)
            ):
                delta = changed_text_deltas[0]
                before_txt = delta["before_text"]
                after_txt = delta["after_text"]
                d_role = delta.get("role")
                d_name = delta.get("stable_name")
                d_lm = delta.get("landmark_role")
                d_lm_name = delta.get("landmark_name")
                hint = delta.get("key_hint") or d_role or "text"
                base_prop = make_property_name(d_role or "text", d_name or after_txt or delta.get("label") or hint, idx)
                c_prop = base_prop
                dup_c = 2
                while c_prop in used_prop_names:
                    c_prop = f"{base_prop}{dup_c}"
                    dup_c += 1
                used_prop_names.add(c_prop)
                idx += 1
                c_scope = None
                if d_lm and d_lm in ("main", "dialog", "alertdialog", "region", "menu", "grid"):
                    if d_lm_name:
                        c_scope = ContainerScopeIR(role=d_lm, match_mode=MatchMode.EXACT, name=d_lm_name)
                    elif d_lm in ("main", "menu"):
                        c_scope = ContainerScopeIR(role=d_lm, match_mode=MatchMode.NONE)
                if d_role and d_name:
                    c_loc = LocatorChainIR(
                        property_name=c_prop,
                        role=d_role,
                        match_mode=MatchMode.EXACT,
                        value=d_name,
                        container=c_scope,
                    )
                else:
                    c_loc = LocatorChainIR(
                        property_name=c_prop,
                        match_mode=MatchMode.TEXT_EXACT,
                        value=after_txt,
                        container=c_scope,
                    )
                locators.append(c_loc)
                loc_lookup[c_prop] = c_loc
                oid = outcome.get("outcome_id") or outcome.get("id") or f"O{obs_idx}"
                _matched_obs_id = next(
                    (c.node_id for c in causal_candidates if c.exact_text == after_txt or c.name == after_txt),
                    f"D{idx}",
                )
                spec_flow.append(
                    SpecCallIR(
                        step_type="assertion",
                        assertion=AssertionIR(
                            obligation_id=oid if re.match(r"^O\d+$", str(oid)) else f"O{obs_idx}",
                            provenance=ProvenanceTag.EXPLICIT_INTENT,
                            description=f"Verify {hint} text changed from {before_txt!r}",
                            kind=AssertionKind.NOT_TO_HAVE_TEXT,
                            target_property=c_prop,
                            expected_value=before_txt,
                            observed_node_id=_matched_obs_id,
                        ),
                    )
                )
                obs_idx += 1
                assertion_added = True
                verified_phrase_added = True
                continue

            # Priority 1: Match against Causal Delta candidates D1..Dk (nodes that changed or appeared after action)
            matched_nodes: list[tuple[ObservedNode, str | tuple[str, str]]] = []
            stop_words = {"the", "a", "an", "and", "or", "are", "is", "items", "item", "visible", "menu", "button", "row", "table", "verify", "assert", "check", "confirm", "with", "that", "this", "from"}

            # Semantic heading resolution: when the workflow outcome asks for a structural
            # heading target (e.g. "main article heading", "page heading", "article title", "h1"),
            # prioritize the destination page's primary heading role node over literal body substrings.
            is_heading_intent = bool(
                re.search(
                    r"\b(?:main\s+(?:article\s+|page\s+)?heading|article\s+(?:heading|title)|page\s+(?:heading|title)|primary\s+heading|top[\s-]level\s+heading|title\s+heading|h1\s+heading|h1)\b",
                    scope_lower,
                )
            )
            if is_heading_intent:
                primary_heading_names: set[str] = set()
                for act in reversed(actions):
                    if isinstance(act, dict) and act.get("observed_primary_headings"):
                        for ph in act["observed_primary_headings"]:
                            if isinstance(ph, dict) and ph.get("name"):
                                primary_heading_names.add(str(ph["name"]).strip().lower())
                        if primary_heading_names:
                            break
                filled_values = [
                    (a.default_test_value or "").strip().lower()
                    for a in action_steps
                    if a.kind in (ActionKind.FILL, ActionKind.PRESS_SEQUENTIALLY) and (a.default_test_value or "").strip()
                ]
                heading_candidates: list[tuple[int, int, ObservedNode, str]] = []
                for h_idx, c in enumerate(causal_candidates):
                    if c.role != "heading" or not (c.name or "").strip():
                        continue
                    if c.landmark_role in ("contentinfo", "navigation"):
                        continue
                    clean_h, _, _ = separate_accessible_name_and_shortcut(c.name or "")
                    h_lbl = (clean_h or c.name or "").strip()
                    if not h_lbl or h_lbl.lower() in action_labels or not _is_valid_text_assertion_candidate(h_lbl):
                        continue
                    score = 0
                    if h_lbl.lower() in primary_heading_names or (c.name or "").strip().lower() in primary_heading_names:
                        score += 4
                    if c.in_causal_delta:
                        score += 3
                    if c.landmark_role in ("main", None, ""):
                        score += 2
                    if any(fv in h_lbl.lower() for fv in filled_values):
                        score += 2
                    heading_candidates.append((score, -h_idx, c, h_lbl))
                if heading_candidates:
                    heading_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
                    _, _, best_h, best_lbl = heading_candidates[0]
                    matched_nodes.append((best_h, best_lbl))

            for c in ([] if matched_nodes else causal_candidates):
                if (c.role or "").strip().lower() in _STRUCTURAL_HEADER_ROLES:
                    continue
                clean_c_name, _, _ = separate_accessible_name_and_shortcut(c.name or '')
                lbl = clean_c_name or c.name
                is_rolled_up_child_delta = bool(c.in_causal_delta and c.exact_text and c.name and c.exact_text != c.name)
                # Exclude static navigation, footer, or banner elements unless explicitly targeted or a causal child-text delta
                if not is_rolled_up_child_delta:
                    if c.landmark_role == "contentinfo" and not any(p in scope_lower for p in ("footer", "contentinfo")):
                        continue
                    if c.landmark_role == "banner":
                        lbl_tokens = [w for w in re.findall(r"[a-z0-9]+", (lbl or "").lower()) if len(w) >= 2]
                        if not any(p in scope_lower for p in ("banner", "header")) and not any(t in scope_lower for t in lbl_tokens):
                            continue
                    if _is_static_nav_target(c.role, c.landmark_role, scope_lower):
                        continue

                clean_c_name, _, _ = separate_accessible_name_and_shortcut(c.name or '')
                lbl = clean_c_name or c.name

                # Exclude action targets (the controls we interacted with)
                if lbl and (lbl.lower() in action_labels or (c.name and c.name.lower() in action_labels)):
                    continue

                # Strict cardinality verification for interactive controls:
                # Reject controls that appear multiple times in the landmark container
                role_clean = c.role if c.role not in ("text", "generic") else None
                if role_clean in ("link", "button", "menuitem", "checkbox", "tab") and cardinality_map.get((c.landmark_role, c.role, c.name), 0) > 1:
                    continue

                # Check for menuitems or controls (e.g. 'Edit', 'Delete')
                # Require word-boundary match or label length >= 4 to avoid accidental substrings (e.g. "it" in "submit")
                if c.name and len(lbl) >= 3 and (re.search(rf'\b{re.escape(lbl.lower())}\b', scope_lower) or re.search(rf'\b{re.escape((c.name or "").lower())}\b', scope_lower)):
                    if lbl.lower() not in stop_words:
                        matched_nodes.append((c, lbl))

                # Multi-token overlap on newly appeared causal delta nodes (e.g. "cart badge shows 1" -> "Cart, 1 items")
                elif c.in_causal_delta and c.name and len(lbl) >= 3:
                    lbl_tokens = [t for t in re.findall(r"[a-z0-9]+", lbl.lower()) if t not in stop_words]
                    if len(lbl_tokens) >= 2 and sum(1 for t in lbl_tokens if re.search(rf"\b{re.escape(t)}\b", scope_lower)) >= 2:
                        matched_nodes.append((c, lbl))

                # Check for text deltas (e.g. 'Page 2 of 4')
                elif c.exact_text and len(c.exact_text) >= 3 and c.exact_text.lower() in scope_lower:
                    if c.exact_text.lower() not in stop_words:
                        matched_nodes.append((c, c.exact_text))

                # Paraphrase support: 'second page' / 'advances to the second page' -> 'Page 2 of 4'
                elif any(p in scope_lower for p in ("second page", "page 2", "page two", "second")) and c.exact_text and "page 2" in c.exact_text.lower():
                    matched_nodes.append((c, c.exact_text))

                # Results count / pagination update support: e.g. "filtered company count and results update" -> "Showing 40 of 1,000+ companies"
                elif any(p in scope_lower for p in ("count", "results", "showing", "filtered")) and c.exact_text:
                    showing_m = re.search(r'Showing\s+\d+\s+of\s+[\d,+]+\s+(\w+)', c.exact_text, re.I)
                    if showing_m:
                        entity_name = showing_m.group(1)
                        count_regex = rf"^Showing\s+\d[\d,.]*\s+of\s+[\d,.]*\+?\s+{re.escape(entity_name)}.*$"
                        matched_nodes.append((c, (c.exact_text, count_regex)))

                # Creation / appearance support: new items appearing in list / table
                elif any(p in scope_lower for p in ("new", "appears", "created", "added", "list")) and c.in_causal_delta and c.role in ("cell", "row", "link", "text", "heading") and (c.name or c.exact_text):
                    val = c.name or c.exact_text
                    if len(val) >= 3 and val.lower() not in stop_words and any(w in val.lower() for w in scope_lower.split() if len(w) >= 4 and w not in stop_words):
                        matched_nodes.append((c, val))

            # Deduplicate matched nodes: prefer delta-grounded and interactive roles over generic/text for same label
            label_to_best_node = {}
            for node, label in matched_nodes:
                match_key = label[0] if isinstance(label, tuple) else label
                if match_key not in label_to_best_node:
                    label_to_best_node[match_key] = (node, label)
                else:
                    curr_node, _ = label_to_best_node[match_key]
                    if (not curr_node.in_causal_delta and node.in_causal_delta) or (
                        curr_node.role in ("text", "generic") and node.role not in ("text", "generic")
                    ):
                        label_to_best_node[match_key] = (node, label)
            unique_matched = list(label_to_best_node.values())

            # Prefer delta-grounded assertions over unchanged pre-existing headings when post-action changes exist
            if unique_matched and action_steps:
                _has_post_action_delta = bool(
                    changed_text_deltas
                    or any(a.get("transient_events") for a in actions if isinstance(a, dict))
                    or any(
                        a.get("after_control_states")
                        and a.get("before_control_states") != a.get("after_control_states")
                        for a in actions
                        if isinstance(a, dict)
                    )
                    or any(
                        str(a.get("before_url") or "") != str(a.get("after_url") or "")
                        for a in actions
                        if isinstance(a, dict)
                    )
                    or any(
                        c.in_causal_delta and not delta_oracle.is_preexisting_node(c.role, c.exact_text or c.name)
                        for c in causal_candidates
                    )
                )
                if _has_post_action_delta:
                    unique_matched = [
                        (node, label_data)
                        for node, label_data in unique_matched
                        if not (
                            node.role == "heading"
                            and not node.in_causal_delta
                            and delta_oracle.is_preexisting_node(
                                "heading",
                                label_data[0] if isinstance(label_data, tuple) else label_data,
                            )
                        )
                    ]

            # Native <option> elements inside a closed <select> are always hidden in Chromium;
            # never bind toBeVisible() outcome assertions to role="option".
            unique_matched = [
                (node, label_data)
                for node, label_data in unique_matched
                if str(getattr(node, "role", "") or "").lower() != "option"
            ]

            if unique_matched:
                for node, label_data in unique_matched:
                    if isinstance(label_data, tuple):
                        label, custom_regex = label_data
                    else:
                        label, custom_regex = label_data, None

                    role_clean = node.role if node.role not in ("text", "generic") else None
                    base_prop = make_property_name(role_clean or "text", label, idx)
                    prop_name = base_prop
                    dup_c = 2
                    while prop_name in used_prop_names:
                        prop_name = f"{base_prop}{dup_c}"
                        dup_c += 1
                    used_prop_names.add(prop_name)

                    # Add enclosing landmark container scope if available
                    container_scope = None
                    if role_clean == "menuitem":
                        # Portal-Aware Menu Container Scoping:
                        # Radix UI and Material UI portal floating dropdown menus to document.body.
                        # Scope every menu interaction explicitly to active open menu container.
                        container_scope = ContainerScopeIR(role="menu", match_mode=MatchMode.NONE)
                    elif node.landmark_role and node.landmark_role in ("main", "dialog", "navigation", "region", "menu"):
                        container_scope = ContainerScopeIR(role=node.landmark_role, match_mode=MatchMode.NONE)

                    _node_frames: list[FrameSelectorIR] = []
                    _act_frame_chain = next(
                        (list(l.frames) for l in reversed(locators) if l.frames),
                        [],
                    )
                    if _act_frame_chain and label:
                        _, _after_snap_obj = _extract_before_after_snapshots(compact_trace)
                        _snap_for_frame = str(_after_snap_obj or compact_trace.get("final_snapshot") or (actions[-1].get("after_snapshot") if actions else "") or "")
                        _iframe_indents: list[int] = []
                        _found_depth = 0
                        for _fln in _snap_for_frame.splitlines():
                            _fstrip = _fln.lstrip()
                            if not _fstrip:
                                continue
                            _findent = len(_fln) - len(_fstrip)
                            while _iframe_indents and _iframe_indents[-1] >= _findent:
                                _iframe_indents.pop()
                            if re.match(r"^-\s*iframe\b", _fstrip, re.I):
                                _iframe_indents.append(_findent)
                                continue
                            if label.lower() in _fstrip.lower():
                                _found_depth = len(_iframe_indents)
                                if _found_depth > 0:
                                    break
                        if _found_depth > 0:
                            _node_frames = _act_frame_chain[:_found_depth]

                    if custom_regex:
                        loc_ir = LocatorChainIR(
                            property_name=prop_name,
                            frames=_node_frames,
                            match_mode=MatchMode.REGEX,
                            value=custom_regex,
                            regex_flags="i",
                            container=container_scope,
                        )
                    elif role_clean and role_clean not in ("generic", "text"):
                        _, detected_shortcut, is_pref = separate_accessible_name_and_shortcut(node.name or "")
                        has_shortcut = detected_shortcut is not None or (node.name and node.name != label)
                        if has_shortcut:
                            loc_ir = LocatorChainIR(
                                property_name=prop_name,
                                frames=_node_frames,
                                role=role_clean,
                                match_mode=MatchMode.REGEX,
                                value=build_bounded_shortcut_regex(label, is_prefix=is_pref),
                                regex_flags="i",
                                container=container_scope,
                            )
                        else:
                            loc_ir = LocatorChainIR(
                                property_name=prop_name,
                                frames=_node_frames,
                                role=role_clean,
                                match_mode=MatchMode.EXACT,
                                value=node.name or label,
                                container=container_scope,
                            )
                    else:
                        if not _is_valid_text_assertion_candidate(label):
                            continue
                        loc_ir = LocatorChainIR(
                            property_name=prop_name,
                            frames=_node_frames,
                            match_mode=MatchMode.TEXT_EXACT,
                            value=label,
                            container=container_scope,
                        )

                    locators.append(loc_ir)
                    idx += 1

                    oid = outcome.get("outcome_id") or outcome.get("id") or f"O{obs_idx}"
                    matching_delta = next(
                        (
                            d for d in changed_text_deltas
                            if d.get("after_text") and d["after_text"] == label
                            and any(kw in scope_lower for kw in ("count", "counter", "total", "summary", "results", "update", "change"))
                        ),
                        None,
                    )
                    if matching_delta and matching_delta.get("before_text"):
                        assert_kind = AssertionKind.NOT_TO_HAVE_TEXT
                        assert_expected = matching_delta["before_text"]
                        assert_desc = f"Verify {label} changed from {matching_delta['before_text']!r}"
                    elif (
                        not node.in_causal_delta
                        and label
                        and re.search(r"\d", label)
                        and any(kw in scope_lower for kw in ("count", "counter", "total", "summary", "results", "update", "change", "filter"))
                    ):
                        assert_kind = AssertionKind.NOT_TO_HAVE_TEXT
                        assert_expected = label
                        assert_desc = f"Verify {label} updated from initial state"
                    elif (
                        node.in_causal_delta
                        and node.exact_text
                        and node.name
                        and node.exact_text != node.name
                    ):
                        prior_child = pre_ancestor_child.get((node.role or "", node.name or ""))
                        if prior_child and prior_child != node.exact_text:
                            assert_kind = AssertionKind.NOT_TO_HAVE_TEXT
                            assert_expected = prior_child
                            assert_desc = f"Verify {label} child text changed from {prior_child!r}"
                        else:
                            assert_kind = AssertionKind.TO_CONTAIN_TEXT
                            assert_expected = node.exact_text
                            assert_desc = f"Verify {label} contains child text {node.exact_text!r}"
                    elif (
                        not custom_regex
                        and label
                        and node.role in ("heading", "cell", "text", "generic", "paragraph", "status", "link")
                        and (
                            re.search(r"\b(?:identity|name|record|user|contact|item|appears|created|added|shows|displays)\b", scope_lower)
                            or any((a.default_test_value or "").lower() in label.lower() for a in action_steps if a.kind == ActionKind.FILL and a.default_test_value)
                        )
                    ):
                        assert_kind = AssertionKind.TO_CONTAIN_TEXT
                        assert_expected = label
                        assert_desc = f"Verify {label} text is present"
                    else:
                        assert_kind = AssertionKind.TO_BE_VISIBLE
                        assert_expected = None
                        assert_desc = f"Verify {label} is visible"

                    _is_async_explicit = bool(
                        re.search(r"\b(?:wait|async|asynchronous|ajax|delay|delayed|loading)\b", all_intent, re.I)
                    )
                    _max_wait_ms = max((int(a.get("observed_wait_ms") or 0) for a in actions if isinstance(a, dict)), default=0)
                    _dyn_timeout_ms = (
                        min(45_000, max(15_000, (int(-(-(_max_wait_ms * 1.5) // 1000)) * 1000) + 5_000))
                        if _max_wait_ms > 0
                        else (20_000 if _is_async_explicit else None)
                    )
                    spec_flow.append(

                        SpecCallIR(

                            step_type="assertion",

                            assertion=AssertionIR(

                                obligation_id=oid if re.match(r"^O\d+$", str(oid)) else f"O{obs_idx}",

                                provenance=ProvenanceTag.EXPLICIT_INTENT,

                                description=assert_desc,

                                kind=assert_kind,

                                target_property=prop_name,

                                expected_value=assert_expected,

                                observed_node_id=node.node_id,

                                timeout_ms=_dyn_timeout_ms if node.in_causal_delta else None,

                            ),

                        )

                    )

                    assertion_added = True

                    obs_idx += 1

                    verified_phrase_added = True



            # Priority 2: Fallback to observed DOM text match if causal diff had no match

            if not verified_phrase_added:

                quoted_matches = re.findall(r"['\"]([^'\"]{2,})['\"]", target_scope)

                grounded_target = None

                is_exact_match = False

                for qm in quoted_matches:

                    qm_clean = qm.strip()

                    for obs in observed_texts:

                        if obs.lower() in action_labels:
                            continue

                        if qm_clean.lower() == obs.lower():

                            grounded_target = obs

                            is_exact_match = True

                            break

                        elif len(qm_clean) >= 3 and qm_clean.lower() in obs.lower():

                            grounded_target = obs

                            break

                    if grounded_target:

                        break



                if not grounded_target:

                    for obs in observed_texts:
                        if obs.lower() in action_labels:
                            continue
                        if not _is_valid_text_assertion_candidate(obs):
                            continue
                        if obs.lower() in scope_lower:
                            grounded_target = obs
                            is_exact_match = True
                            break

                if grounded_target and _is_valid_text_assertion_candidate(grounded_target):

                    target_node = next(
                        (n for n in post_nodes if n.get("name") == grounded_target or n.get("exact_text") == grounded_target),
                        None
                    )
                    if not target_node:
                        target_node = next(
                            (n for n in post_nodes if grounded_target in (n.get("name") or "") or grounded_target in (n.get("exact_text") or "")),
                            None
                        )
                    target_lm = target_node.get("landmark_role") if target_node else None
                    target_role = target_node.get("role") if target_node else None
                    if not _is_static_nav_target(target_role, target_lm, scope_lower) and not (
                        target_lm in ("contentinfo", "banner") and not any(p in scope_lower for p in ("footer", "banner", "header"))
                    ):
                        prop_name = make_property_name("text", grounded_target, idx)
                        if action_steps and (
                            delta_oracle.is_preexisting_node(target_role, grounded_target)
                            or (ablation_feedback and ablation_feedback.is_property_excluded(prop_name))
                        ):
                            continue

                        container_scope = None
                        if target_lm and target_lm in ("main", "dialog", "navigation", "region", "menu"):
                            container_scope = ContainerScopeIR(role=target_lm, match_mode=MatchMode.NONE)

                        loc_ir = LocatorChainIR(
                            property_name=prop_name,
                            match_mode=MatchMode.TEXT_EXACT if is_exact_match else MatchMode.TEXT_SUBSTRING,
                            value=grounded_target,
                            container=container_scope,
                        )
                        locators.append(loc_ir)
                        idx += 1

                        oid = outcome.get("outcome_id") or outcome.get("id") or f"O{obs_idx}"
                        spec_flow.append(
                            SpecCallIR(
                                step_type="assertion",
                                assertion=AssertionIR(
                                    obligation_id=oid if re.match(r"^O\d+$", str(oid)) else f"O{obs_idx}",
                                    provenance=ProvenanceTag.EXPLICIT_INTENT,
                                    description=f"Verify {grounded_target}",
                                    kind=AssertionKind.TO_BE_VISIBLE,
                                    target_property=prop_name,
                                ),
                            )
                        )
                        assertion_added = True
                        obs_idx += 1
                        verified_phrase_added = True
                        break



        # Dynamic Unique Payload Persistence Readback (Issue 6 CRUD Invariant)
        # Suppress readback on auth/login forms (username/password inputs are cleared/navigated away)
        is_auth_form = bool(
            re.search(r"\b(?:log\s*in|sign\s*in|authenticate)\b", all_intent, re.I)
            or any(
                a.kind == ActionKind.FILL
                and any(k in (a.target_property or "").lower() for k in ("password", "username", "passcode", "pin"))
                for a in action_steps
            )
        )
        final_snap_lower = str(final_snap or "").lower()
        earlier_snaps_lower = " ".join(
            [str(s or "").lower() for s in snaps_list[:-1]]
            + [str((a.get("after_snapshot") or "")).lower() for a in actions[:-1] if isinstance(a, dict)]
        )
        if not is_auth_form:
            for act_step in action_steps:
                if act_step.kind == ActionKind.FILL and act_step.default_test_value and (
                    len(act_step.default_test_value) >= 4
                    or (
                        len(act_step.default_test_value.strip()) >= 1
                        and delta_oracle.should_use_value_readback(
                            value=act_step.default_test_value,
                            target_property=act_step.target_property,
                            was_created_earlier=False,
                        )
                    )
                ):
                    val = act_step.default_test_value
                    val_low = val.lower()
                    in_final = (val_low in final_snap_lower) if final_snap_lower else True
                    was_created_earlier = val_low in earlier_snaps_lower
                    if not in_final and not was_created_earlier:
                        continue
                    if not any(c.assertion and (c.assertion.expected_value == val or (c.assertion.target_property and "readback" in c.assertion.target_property)) for c in spec_flow):
                        use_value_check = delta_oracle.should_use_value_readback(
                            value=val,
                            target_property=act_step.target_property,
                            was_created_earlier=was_created_earlier,
                        )
                        _t_loc_val = loc_lookup.get(act_step.target_property)
                        _t_name_low = ((_t_loc_val.value if _t_loc_val else "") or "").strip().lower()
                        _cs_retained = False
                        _cs_cleared = False
                        _last_a_cs = (actions[-1].get("after_control_states") or []) if actions and isinstance(actions[-1], dict) else []
                        if isinstance(_last_a_cs, list) and _last_a_cs:
                            for _c_st in _last_a_cs:
                                if not isinstance(_c_st, dict):
                                    continue
                                if str(_c_st.get("role") or "").strip().lower() not in ("textbox", "searchbox", "combobox", "spinbutton"):
                                    continue
                                _cn_low = str(_c_st.get("accessible_name") or _c_st.get("key") or "").strip().lower()
                                if _t_name_low and _cn_low and _cn_low != _t_name_low and _t_name_low not in _cn_low:
                                    continue
                                _dv = str(_c_st.get("dom_value") or "").strip().lower()
                                if val_low in _dv:
                                    _cs_retained = True
                                elif _dv == "":
                                    _cs_cleared = True
                        _submitted_via_enter = False
                        for _ra in actions:
                            if not isinstance(_ra, dict):
                                continue
                            _ra_obj = _ra.get("action") if isinstance(_ra.get("action"), dict) else {}
                            _ra_kind = str(_ra_obj.get("action") or _ra.get("action") or "").strip().lower()
                            _ra_txt = str(_ra.get("text") or _ra_obj.get("text") or _ra.get("value") or "").strip().lower()
                            if _ra_txt == val_low and bool(_ra.get("submit") or _ra_obj.get("submit")):
                                _submitted_via_enter = True
                                break
                            if _ra_kind in ("press_key", "press") and str(_ra.get("key") or _ra_obj.get("key") or "").strip().lower() == "enter":
                                _ra_tgt_n = str((_ra.get("target") or {}).get("name") or "").strip().lower()
                                if not _t_name_low or _ra_tgt_n == _t_name_low:
                                    _submitted_via_enter = True
                                    break
                        if _cs_retained:
                            input_retains_val = True
                        elif _cs_cleared:
                            input_retains_val = False
                        elif _submitted_via_enter:
                            input_retains_val = any(
                                val_low in ln and any(r in ln for r in ("textbox", "searchbox", "combobox", "spinbutton"))
                                for ln in final_snap_lower.splitlines()
                            ) if final_snap_lower else False
                        else:
                            input_retains_val = True
                        _final_rn = compact_trace.get("final_role_names") if isinstance(compact_trace, dict) else None
                        _input_visible_in_final = True
                        if _final_rn:
                            _input_visible_in_final = any(
                                isinstance(rn, (list, tuple))
                                and len(rn) >= 2
                                and str(rn[0] or "").lower() in ("textbox", "searchbox", "combobox", "spinbutton")
                                and (not _t_name_low or _t_name_low == str(rn[1] or "").strip().lower())
                                for rn in _final_rn
                            )
                        elif final_snap_lower:
                            _input_visible_in_final = any(
                                any(r in ln for r in ("textbox", "searchbox", "combobox", "spinbutton"))
                                and (not _t_name_low or _t_name_low in ln)
                                for ln in final_snap_lower.splitlines()
                            )
                        if use_value_check and in_final and input_retains_val and _input_visible_in_final:
                            spec_flow.append(
                                SpecCallIR(
                                    step_type="assertion",
                                    assertion=AssertionIR(
                                        obligation_id=f"O{obs_idx}",
                                        provenance=ProvenanceTag.OBSERVED_OUTCOME,
                                        description=f"Persistence readback: verify input {act_step.target_property} retains {val!r}",
                                        kind=AssertionKind.TO_HAVE_VALUE,
                                        target_property=act_step.target_property,
                                        expected_value=val,
                                    ),
                                )
                            )
                        else:
                            cap = act_step.target_property[0].upper() + act_step.target_property[1:]
                            readback_prop = f"readback{cap}"
                            dup_c = 2
                            while readback_prop in used_prop_names:
                                readback_prop = f"readback{cap}{dup_c}"
                                dup_c += 1
                            used_prop_names.add(readback_prop)
                            locators.append(
                                LocatorChainIR(
                                    property_name=readback_prop,
                                    match_mode=MatchMode.TEXT_SUBSTRING,
                                    value=val,
                                    nth_index=0,
                                )
                            )
                            if not in_final and was_created_earlier:
                                rb_kind = AssertionKind.NOT_TO_BE_VISIBLE
                                rb_desc = f"Verify deleted payload {val!r} is no longer visible"
                            else:
                                rb_kind = AssertionKind.TO_BE_VISIBLE
                                rb_desc = f"Persistence readback: verify payload {val!r} rendered in destination view"
                            spec_flow.append(
                                SpecCallIR(
                                    step_type="assertion",
                                    assertion=AssertionIR(
                                        obligation_id=f"O{obs_idx}",
                                        provenance=ProvenanceTag.OBSERVED_OUTCOME,
                                        description=rb_desc,
                                        kind=rb_kind,
                                        target_property=readback_prop,
                                    ),
                                )
                            )
                        obs_idx += 1
                        assertion_added = True
                        if not changed_text_deltas:
                            verified_phrase_added = True

        if ablation_feedback and getattr(ablation_feedback, "differential_witnesses", ()):
            for w in ablation_feedback.differential_witnesses:
                w_kind = str(w.get("kind") or "")
                w_role = str(w.get("target_role") or "")
                w_name = str(w.get("target_name") or "")
                w_val = str(w.get("expected_value") or "")
                w_prop = str(w.get("target_property") or "")
                if w_kind == "to_have_url" and w_val:
                    if not any(c.assertion and c.assertion.kind == AssertionKind.TO_HAVE_URL and c.assertion.expected_value == w_val for c in spec_flow):
                        spec_flow.append(
                            SpecCallIR(
                                step_type="assertion",
                                assertion=AssertionIR(
                                    obligation_id=f"O{obs_idx}",
                                    provenance=ProvenanceTag.STATE_TRANSITION,
                                    description=f"Pin URL transition to {w_val!r}",
                                    kind=AssertionKind.TO_HAVE_URL,
                                    expected_value=w_val,
                                ),
                            )
                        )
                        obs_idx += 1
                        assertion_added = True
                    continue

                if w_kind in ("to_have_value", "to_be_checked"):
                    matched_step = next(
                        (
                            a for a in action_steps
                            if a.target_property and (
                                a.target_property == w_prop
                                or (w_name and w_name.lower() in a.target_property.lower())
                            )
                        ),
                        None,
                    )
                    pin_prop = matched_step.target_property if matched_step else w_prop
                    if not pin_prop and w_name:
                        pin_prop = _allocate_locator_for_target(
                            {"role": w_role or "textbox", "name": w_name},
                            default_role_hint=w_role or "textbox",
                        )
                    if pin_prop:
                        ak = AssertionKind.TO_HAVE_VALUE if w_kind == "to_have_value" else AssertionKind.TO_BE_CHECKED
                        if not any(c.assertion and c.assertion.kind == ak and c.assertion.target_property == pin_prop for c in spec_flow):
                            spec_flow.append(
                                SpecCallIR(
                                    step_type="assertion",
                                    assertion=AssertionIR(
                                        obligation_id=f"O{obs_idx}",
                                        provenance=ProvenanceTag.STATE_TRANSITION,
                                        description=f"Pin differential state for {pin_prop}",
                                        kind=ak,
                                        target_property=pin_prop,
                                        expected_value=w_val if ak == AssertionKind.TO_HAVE_VALUE else None,
                                    ),
                                )
                            )
                            obs_idx += 1
                            assertion_added = True
                    continue

                if w_kind in ("not_to_be_visible", "to_contain_text") and (w_name or w_val):
                    text_target = w_name or w_val
                    ak = AssertionKind.NOT_TO_BE_VISIBLE if w_kind == "not_to_be_visible" else AssertionKind.TO_CONTAIN_TEXT
                    if any(
                        c.assertion and c.assertion.kind == ak and (c.assertion.expected_value == text_target or text_target.lower() in (c.assertion.description or "").lower())
                        for c in spec_flow
                    ):
                        continue
                    base_p = make_property_name(w_role or "text", text_target, idx)
                    pin_p = base_p
                    dup_i = 2
                    while pin_p in used_prop_names:
                        pin_p = f"{base_p}{dup_i}"
                        dup_i += 1
                    used_prop_names.add(pin_p)
                    idx += 1
                    locators.append(
                        LocatorChainIR(
                            property_name=pin_p,
                            match_mode=MatchMode.TEXT_SUBSTRING,
                            value=text_target,
                            nth_index=0,
                        )
                    )
                    spec_flow.append(
                        SpecCallIR(
                            step_type="assertion",
                            assertion=AssertionIR(
                                obligation_id=f"O{obs_idx}",
                                provenance=ProvenanceTag.STATE_TRANSITION,
                                description=f"Pin differential witness {text_target!r}",
                                kind=ak,
                                target_property=pin_p,
                                expected_value=text_target if ak == AssertionKind.TO_CONTAIN_TEXT else None,
                            ),
                        )
                    )
                    obs_idx += 1
                    assertion_added = True
                    verified_phrase_added = True



        if not verified_phrase_added and disappeared_dialogs:
            for dlg in disappeared_dialogs:
                dlg_prop = _allocate_locator_for_target(
                    {"role": dlg["role"], "name": dlg["name"]},
                    default_role_hint=dlg["role"],
                )
                spec_flow.append(
                    SpecCallIR(
                        step_type="assertion",
                        assertion=AssertionIR(
                            obligation_id=f"O{obs_idx}",
                            provenance=ProvenanceTag.OBSERVED_OUTCOME,
                            description=f"Verify {dlg['name']} {dlg['role']} closed",
                            kind=AssertionKind.NOT_TO_BE_VISIBLE,
                            target_property=dlg_prop,
                        ),
                    )
                )
                obs_idx += 1
                assertion_added = True
                verified_phrase_added = True

        if not verified_phrase_added and changed_text_deltas:
            for delta in changed_text_deltas:
                before_txt = delta["before_text"]
                after_txt = delta["after_text"]
                d_role = delta.get("role")
                d_name = delta.get("stable_name")
                d_lm = delta.get("landmark_role")
                d_lm_name = delta.get("landmark_name")

                hint = delta.get("key_hint") or d_role or "text"
                base_prop = make_property_name(d_role or "text", d_name or after_txt or delta.get("label") or hint, idx)
                c_prop = base_prop
                dup_c = 2
                while c_prop in used_prop_names:
                    c_prop = f"{base_prop}{dup_c}"
                    dup_c += 1
                used_prop_names.add(c_prop)

                c_scope = None
                if d_lm and d_lm in ("main", "dialog", "alertdialog", "region", "menu", "grid"):
                    if d_lm_name:
                        c_scope = ContainerScopeIR(role=d_lm, match_mode=MatchMode.EXACT, name=d_lm_name)
                    elif d_lm in ("main", "menu"):
                        c_scope = ContainerScopeIR(role=d_lm, match_mode=MatchMode.NONE)

                if d_role and d_name:
                    c_loc = LocatorChainIR(
                        property_name=c_prop,
                        role=d_role,
                        match_mode=MatchMode.EXACT,
                        value=d_name,
                        container=c_scope,
                    )
                elif d_role and c_scope is not None:
                    c_loc = LocatorChainIR(
                        property_name=c_prop,
                        role=d_role,
                        match_mode=MatchMode.NONE,
                        container=c_scope,
                    )
                else:
                    c_loc = LocatorChainIR(
                        property_name=c_prop,
                        match_mode=MatchMode.TEXT_EXACT,
                        value=after_txt,
                        container=c_scope,
                    )

                locators.append(c_loc)
                loc_lookup[c_prop] = c_loc
                idx += 1
                primary_oid = "O1"
                if workflow_outcomes and isinstance(workflow_outcomes, list):
                    for wo in workflow_outcomes:
                        if isinstance(wo, dict) and (wo.get("outcome_id") or wo.get("id")):
                            cand_oid = str(wo.get("outcome_id") or wo.get("id"))
                            if re.match(r"^O\d+$", cand_oid):
                                primary_oid = cand_oid
                                break
                _obs_id2 = next(
                    (c.node_id for c in causal_candidates if c.exact_text == after_txt or c.name == after_txt),
                    None,
                )
                spec_flow.append(
                    SpecCallIR(
                        step_type="assertion",
                        assertion=AssertionIR(
                            obligation_id=primary_oid,
                            provenance=ProvenanceTag.EXPLICIT_INTENT if workflow_outcomes else ProvenanceTag.OBSERVED_OUTCOME,
                            description=f"Verify {hint} text changed from {before_txt!r}",
                            kind=AssertionKind.NOT_TO_HAVE_TEXT,
                            target_property=c_prop,
                            expected_value=before_txt,
                            observed_node_id=_obs_id2,
                        ),
                    )
                )
                obs_idx += 1
                assertion_added = True
                verified_phrase_added = True
                break

        if not verified_phrase_added:
            _raw_select_acts = [
                a for a in actions
                if isinstance(a, dict)
                and (
                    (isinstance(a.get("action"), dict) and a["action"].get("action") in ("select", "select_option"))
                    or a.get("action") in ("select", "select_option")
                )
            ]
            _select_act_cursor = 0
            for act_step in action_steps:
                if act_step.kind == ActionKind.SELECT_OPTION and act_step.default_test_value:
                    _expected_dom_val = act_step.default_test_value
                    _raw_sa = (
                        _raw_select_acts[_select_act_cursor]
                        if _select_act_cursor < len(_raw_select_acts)
                        else (_raw_select_acts[-1] if _raw_select_acts else None)
                    )
                    _select_act_cursor += 1
                    if isinstance(_raw_sa, dict):
                        _sa_before_cs = _raw_sa.get("before_control_states") or []
                        _sa_after_cs = _raw_sa.get("after_control_states") or []
                        _sa_b_by_key = {
                            str(c.get("key") or ""): c
                            for c in _sa_before_cs
                            if isinstance(c, dict) and c.get("key")
                        }
                        _t_loc = loc_lookup.get(act_step.target_property)
                        _t_name = str(getattr(_t_loc, "value", "") or "").strip().lower()
                        _t_role = str(getattr(_t_loc, "role", "") or "").strip().lower()
                        _resolved_from_cs = None
                        for _ac in _sa_after_cs:
                            if not isinstance(_ac, dict):
                                continue
                            _ac_role = str(_ac.get("role") or "").strip().lower()
                            if _ac_role not in ("combobox", "listbox"):
                                continue
                            _dv = str(_ac.get("dom_value") or "").strip()
                            if not _dv:
                                continue
                            _sl = str(_ac.get("selected_label") or "").strip()
                            _ac_name = str(_ac.get("accessible_name") or _ac.get("name") or "").strip().lower()
                            _bc = _sa_b_by_key.get(str(_ac.get("key") or "")) or {}
                            _bdv = str(_bc.get("dom_value") or "").strip()
                            _name_match = bool(_t_name and _ac_name and _t_name == _ac_name)
                            _role_match = bool(_t_role and _ac_role == _t_role)
                            if (
                                _name_match
                                or (_sl and _sl.lower() == str(act_step.default_test_value).strip().lower())
                                or _dv == str(act_step.default_test_value).strip()
                                or (_dv != _bdv and (_role_match or not _t_role))
                            ):
                                _resolved_from_cs = _dv
                                break
                        if _resolved_from_cs:
                            _expected_dom_val = _resolved_from_cs
                        else:
                            _sa_bv = _raw_sa.get("before_input_values") or {}
                            _sa_av = _raw_sa.get("after_input_values") or {}
                            if isinstance(_sa_bv, dict) and isinstance(_sa_av, dict):
                                for _k, _nv in _sa_av.items():
                                    _nvs = str(_nv or "").strip()
                                    if _nvs and _nvs != str(_sa_bv.get(_k, "") or "").strip():
                                        _expected_dom_val = _nvs
                                        break
                    spec_flow.append(
                        SpecCallIR(
                            step_type="assertion",
                            assertion=AssertionIR(
                                obligation_id=f"O{obs_idx}",
                                provenance=ProvenanceTag.OBSERVED_OUTCOME,
                                description=f"Verify selected option value {_expected_dom_val!r}",
                                kind=AssertionKind.TO_HAVE_VALUE,
                                target_property=act_step.target_property,
                                expected_value=_expected_dom_val,
                            ),
                        )
                    )
                    obs_idx += 1
                    assertion_added = True
                    verified_phrase_added = True
                    break

        if not verified_phrase_added:

            last_loc = locators[-1]
            is_vacuous_self = last_loc.property_name in clicked_props
            is_static_nav = _is_static_nav_target(
                last_loc.role,
                last_loc.container.role if last_loc.container else None,
                all_intent.lower(),
            )

            if not is_vacuous_self and not is_static_nav:
                first_oid = None

                if workflow_outcomes and isinstance(workflow_outcomes, list):

                    for o in workflow_outcomes:

                        if isinstance(o, dict) and o.get("outcome_id"):

                            first_oid = o["outcome_id"]

                            break

                spec_flow.append(

                    SpecCallIR(

                        step_type="assertion",

                        assertion=AssertionIR(

                            obligation_id=first_oid or f"O{obs_idx}",

                            provenance=ProvenanceTag.EXPLICIT_INTENT,

                            description=f"Verify {last_loc.property_name} state",

                            kind=AssertionKind.TO_BE_VISIBLE,

                            target_property=last_loc.property_name,

                        ),

                    )

                )

                assertion_added = True



    # Gate 1: Single authoritative ControlSnapshot delta pass (redundant snapshot-regex TO_BE_CHECKED passes removed)
    import ast as _ast_cs
    has_behavioral_assertion = any(
        c.assertion and c.assertion.kind != AssertionKind.TO_HAVE_URL
        for c in spec_flow
    )
    _cs_toggle_by_action: dict[int, AssertionIR] = {}
    _uuid_or_random_re = re.compile(
        r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,})$",
        re.I,
    )

    def _parse_target_container_scope(tgt_dict: dict) -> tuple[str, str]:
        if not isinstance(tgt_dict, dict):
            return "", ""
        c_anchor = str(tgt_dict.get("container_anchor_text") or "").strip()
        c_raw = tgt_dict.get("container")
        c_role = ""
        if isinstance(c_raw, dict):
            c_role = str(c_raw.get("role") or "").strip().lower()
            if not c_anchor:
                c_anchor = str(c_raw.get("anchor") or c_raw.get("name") or c_raw.get("has_text") or "").strip()
        elif isinstance(c_raw, str) and c_raw.strip().startswith("{"):
            try:
                parsed_c = _ast_cs.literal_eval(c_raw)
                if isinstance(parsed_c, dict):
                    c_role = str(parsed_c.get("role") or "").strip().lower()
                    if not c_anchor:
                        c_anchor = str(parsed_c.get("anchor") or parsed_c.get("name") or parsed_c.get("has_text") or "").strip()
            except Exception:
                pass
        return c_role, c_anchor

    def _cs_scope_for_control(c_obj: dict, act_tgt: dict) -> tuple[str, str]:
        cr = str(c_obj.get("container_role") or "").strip().lower()
        cn = str(c_obj.get("container_name") or "").strip()
        if not cn and isinstance(act_tgt, dict):
            t_role = str(act_tgt.get("role") or "").strip().lower()
            t_name = str(act_tgt.get("name") or "").strip().lower()
            c_role = str(c_obj.get("role") or "").strip().lower()
            c_name = str(c_obj.get("accessible_name") or "").strip().lower()
            if t_role == c_role and (not t_name or t_name == c_name):
                t_cr, t_cn = _parse_target_container_scope(act_tgt)
                if t_cn and (not cr or not t_cr or cr == t_cr or {cr, t_cr} <= {"row", "listitem"}):
                    cr = cr or t_cr
                    cn = t_cn
        return cr, cn

    def _loc_matches_scope(loc: LocatorChainIR, cr: str, cn: str) -> bool:
        l_cr = (loc.container.role or "").strip().lower() if loc.container else ""
        l_cn = (loc.container.has_text or loc.container.name or "").strip() if loc.container else ""
        if cn:
            if not l_cn:
                return False
            if cr and l_cr and l_cr != cr and not ({cr, l_cr} <= {"row", "listitem"}):
                return False
            cn_l = cn.lower()
            lcn_l = l_cn.lower()
            return lcn_l == cn_l or lcn_l in cn_l or cn_l in lcn_l
        # No row/container anchor on control: do not bind to a row/listitem-scoped locator
        if l_cr in ("row", "listitem") and l_cn:
            return False
        return True

    def _synthesize_legacy_toggle_cs(act_dict: dict) -> tuple[list[dict], list[dict]]:
        """Adapter for legacy snapshot-only traces lacking before/after_control_states."""
        tgt = act_dict.get("target") if isinstance(act_dict.get("target"), dict) else {}
        t_role = str(tgt.get("role") or "").strip().lower()
        t_name = str(tgt.get("name") or "").strip()
        if t_role not in ("checkbox", "switch", "radio") or not t_name:
            return [], []
        b_s = str(act_dict.get("before_snapshot") or "")
        a_s = str(act_dict.get("after_snapshot") or "")
        if not b_s or not a_s:
            return [], []
        chk_re = re.compile(rf"-\s+{re.escape(t_role)}\s+\"{re.escape(t_name)}\"[^\n]*\[checked\]", re.I)
        b_has = bool(chk_re.search(b_s))
        a_has = bool(chk_re.search(a_s))
        if b_has == a_has:
            return [], []
        t_cr, t_cn = _parse_target_container_scope(tgt)
        base = {
            "key": t_name,
            "role": t_role,
            "accessible_name": t_name,
            "visible": True,
            "container_role": t_cr,
            "container_name": t_cn,
            "role_index": int(tgt.get("observed_index") or 0),
        }
        return [{**base, "checked": b_has}], [{**base, "checked": a_has}]

    _emitted_value_delta = False
    for rev_offset, act in enumerate(reversed(actions)):
        if not isinstance(act, dict):
            continue
        act_obj = act.get("action") if isinstance(act.get("action"), dict) else {}
        act_kind = str(act_obj.get("action") or act.get("action") or "").strip().lower()
        if act_kind in ("type", "fill_form", "select"):
            continue
        orig_idx = len(actions) - 1 - rev_offset
        act_tgt = act.get("target") if isinstance(act.get("target"), dict) else {}
        has_later_submit_or_nav = False
        has_later_delete = False
        for later in actions[orig_idx + 1:]:
            if not isinstance(later, dict):
                continue
            if str(later.get("before_url") or "") != str(later.get("after_url") or ""):
                has_later_submit_or_nav = True
            l_act = later.get("action") if isinstance(later.get("action"), dict) else {}
            l_tgt = later.get("target") if isinstance(later.get("target"), dict) else {}
            l_name = str(l_tgt.get("name") or "")
            if bool(l_act.get("submit")) or re.search(
                r"\b(?:submit|register|sign\s*up|create|save|confirm|place\s*order|complete|checkout|pay|login|log\s*in|sign\s*in)\b",
                l_name,
                re.I,
            ):
                has_later_submit_or_nav = True
            if re.search(r"\b(?:delete|remove|destroy|clear)\b", l_name, re.I):
                has_later_delete = True

        # Typed ControlSnapshot dispatch (sole TO_BE_CHECKED / select / value-delta engine)
        b_cs_list = act.get("before_control_states") or []
        a_cs_list = act.get("after_control_states") or []
        _using_legacy_snap_adapter = False
        if not (isinstance(a_cs_list, list) and a_cs_list):
            b_cs_list, a_cs_list = _synthesize_legacy_toggle_cs(act)
            _using_legacy_snap_adapter = bool(a_cs_list)

        if isinstance(a_cs_list, list) and a_cs_list:
            b_by_key = {
                str(c.get("key") or ""): c
                for c in (b_cs_list if isinstance(b_cs_list, list) else [])
                if isinstance(c, dict) and c.get("key")
            }
            b_by_scoped_tuple = {
                (
                    str(c.get("role") or "").strip().lower(),
                    str(c.get("accessible_name") or "").strip().lower(),
                    str(c.get("container_role") or "").strip().lower(),
                    str(c.get("container_name") or "").strip().lower(),
                    int(c.get("role_index") or 0),
                ): c
                for c in (b_cs_list if isinstance(b_cs_list, list) else [])
                if isinstance(c, dict)
            }
            b_by_tuple = {
                (str(c.get("role") or ""), str(c.get("accessible_name") or "").strip(), int(c.get("role_index") or 0)): c
                for c in (b_cs_list if isinstance(b_cs_list, list) else [])
                if isinstance(c, dict)
            }
            vis_role_name_counts = Counter(
                (str(c.get("role") or "").strip().lower(), str(c.get("accessible_name") or "").strip().lower())
                for c in a_cs_list
                if isinstance(c, dict) and c.get("visible", True)
            )
            has_main_lm_cs = bool(re.search(r"^\s*-\s*main\b", str(final_snap or ""), re.M))

            def _cs_container(c_obj: dict, _cr: str, _cn: str) -> Optional[ContainerScopeIR]:
                if _cr in ("main", "dialog", "alertdialog", "region", "row", "listitem"):
                    if _cn:
                        if _cr in ("row", "listitem"):
                            return ContainerScopeIR(role=_cr, match_mode=MatchMode.NONE, has_text=_cn)
                        return ContainerScopeIR(role=_cr, match_mode=MatchMode.EXACT, name=_cn)
                    if _cr == "main":
                        return ContainerScopeIR(role="main", match_mode=MatchMode.NONE)
                if has_main_lm_cs:
                    return ContainerScopeIR(role="main", match_mode=MatchMode.NONE)
                return None

            def _reuse_or_alloc_cs_locator(c_obj: dict) -> Optional[str]:
                nonlocal idx
                c_role = str(c_obj.get("role") or "").strip().lower()
                acc_name = str(c_obj.get("accessible_name") or "").strip()
                c_key = str(c_obj.get("key") or "").strip()
                r_idx = max(0, int(c_obj.get("role_index") or 0))
                is_named = bool(acc_name and acc_name.lower() != c_role)
                cr, cn = _cs_scope_for_control(c_obj, act_tgt)

                for loc in locators:
                    if loc.semantic_role != c_role:
                        continue
                    if not _loc_matches_scope(loc, cr, cn):
                        continue
                    if is_named and loc.value and loc.value.strip().lower() == acc_name.lower():
                        return loc.property_name
                    if not is_named and loc.match_mode == MatchMode.NONE and (loc.nth_index or 0) == r_idx:
                        return loc.property_name

                c_scope = _cs_container(c_obj, cr, cn)
                if not is_named and c_scope is None:
                    return None
                prop = make_property_name(c_role or "textbox", acc_name or c_key or f"{c_role}_{r_idx}", idx)
                dup_c = 2
                while prop in used_prop_names:
                    prop = f"{make_property_name(c_role or 'textbox', acc_name or c_key or c_role, idx)}{dup_c}"
                    dup_c += 1
                used_prop_names.add(prop)
                if is_named:
                    dup_vis = (vis_role_name_counts[(c_role, acc_name.lower())] > 1) and (c_scope is None or not (c_scope.has_text or c_scope.name))
                    locators.append(
                        LocatorChainIR(
                            property_name=prop,
                            role=c_role,
                            match_mode=MatchMode.EXACT,
                            value=acc_name,
                            nth_index=r_idx if dup_vis else None,
                            container=c_scope,
                        )
                    )
                else:
                    locators.append(
                        LocatorChainIR(
                            property_name=prop,
                            role=c_role,
                            match_mode=MatchMode.NONE,
                            value=None,
                            nth_index=r_idx,
                            container=c_scope,
                        )
                    )
                idx += 1
                return prop

            emitted_typed = False
            for after_c in a_cs_list:
                if not isinstance(after_c, dict):
                    continue
                c_role = str(after_c.get("role") or "").strip().lower()
                acc_name = str(after_c.get("accessible_name") or "").strip()
                c_key = str(after_c.get("key") or "").strip()
                r_idx = max(0, int(after_c.get("role_index") or 0))
                a_cr = str(after_c.get("container_role") or "").strip().lower()
                a_cn = str(after_c.get("container_name") or "").strip().lower()
                before_c = (
                    b_by_scoped_tuple.get((c_role, acc_name.lower(), a_cr, a_cn, r_idx))
                    or b_by_key.get(c_key)
                    or b_by_tuple.get((c_role, acc_name, r_idx))
                    or {}
                )

                # 1. Boolean toggle (checkbox/radio/switch) ? allow opacity:0 hidden native inputs when checked flipped
                if c_role in ("checkbox", "radio", "switch"):
                    a_chk = after_c.get("checked")
                    b_chk = before_c.get("checked")
                    if not after_c.get("visible", True) and not (isinstance(a_chk, bool) and isinstance(b_chk, bool) and a_chk != b_chk):
                        continue
                    is_true_flip = isinstance(a_chk, bool) and (
                        (isinstance(b_chk, bool) and a_chk != b_chk)
                        or (b_chk is None and a_chk is True and str(act_tgt.get("role") or "").strip().lower() == c_role)
                    )
                    if is_true_flip:
                        t_prop = _reuse_or_alloc_cs_locator(after_c)
                        if t_prop:
                            chk_cp = AssertionCheckpoint(
                                step_id=f"step_{orig_idx + 1}",
                                requirement_id="O1",
                                expected_state=f"Control '{acc_name or c_key}' checked state is {a_chk}",
                                target_node_or_container=t_prop,
                                assertion_type=AssertionKind.TO_BE_CHECKED,
                                expected_value=str(a_chk).lower(),
                                category=CheckpointCategory.STATE_TRANSITION if (has_later_submit_or_nav or has_later_delete) else CheckpointCategory.WORKFLOW_OUTCOME,
                                evidence=f"ControlSnapshot checked delta: {c_key}: {b_chk!r} -> {a_chk!r}",
                            )
                            chk_assert = AssertionIR(
                                obligation_id="O1",
                                provenance=ProvenanceTag.EXPLICIT_INTENT,
                                description=f"Verify {c_role} '{acc_name or c_key}' is {'checked' if a_chk else 'unchecked'}",
                                kind=AssertionKind.TO_BE_CHECKED,
                                negated=not a_chk,
                                target_property=t_prop,
                                checkpoint=chk_cp,
                            )
                            if orig_idx not in _cs_toggle_by_action:
                                _cs_toggle_by_action[orig_idx] = chk_assert
                            if (
                                not has_later_submit_or_nav
                                and not has_later_delete
                                and not any(
                                    c.assertion
                                    and c.assertion.kind == AssertionKind.TO_BE_CHECKED
                                    and c.assertion.target_property == t_prop
                                    and c.assertion.negated == (not a_chk)
                                    for c in spec_flow
                                )
                            ):
                                _t_loc_chk = loc_lookup.get(t_prop) or next((l for l in locators if l.property_name == t_prop), None)
                                _t_cont = getattr(_t_loc_chk, "container", None)
                                _t_has_text = (getattr(_t_cont, "has_text", None) or "").strip() if _t_cont else ""
                                _skip_stale_chk = False
                                _final_rn_chk = compact_trace.get("final_role_names") if isinstance(compact_trace, dict) else []
                                _has_text_missing_in_final = False
                                if _t_has_text:
                                    if isinstance(_final_rn_chk, list) and _final_rn_chk:
                                        _has_text_missing_in_final = not any(
                                            isinstance(_rn, (list, tuple))
                                            and len(_rn) >= 2
                                            and _t_has_text.lower() in str(_rn[1] or "").lower()
                                            for _rn in _final_rn_chk
                                        )
                                    elif final_snap_lower:
                                        _has_text_missing_in_final = _t_has_text.lower() not in final_snap_lower
                                if _has_text_missing_in_final:
                                    _lead_tok = _t_has_text.split()[0].lower() if _t_has_text.split() else ""
                                    _updated_row_text = None
                                    if _lead_tok and isinstance(_final_rn_chk, list):
                                        for _rn in _final_rn_chk:
                                            if (
                                                isinstance(_rn, (list, tuple))
                                                and len(_rn) >= 2
                                                and str(_rn[0] or "").lower() == str(getattr(_t_cont, "role", "") or "").lower()
                                                and _lead_tok in str(_rn[1] or "").lower()
                                            ):
                                                _updated_row_text = str(_rn[1]).strip()
                                                break
                                    if _updated_row_text and _t_loc_chk is not None:
                                        _fresh_prop = f"{t_prop}Final"
                                        _fc = 2
                                        while _fresh_prop in used_prop_names:
                                            _fresh_prop = f"{t_prop}Final{_fc}"
                                            _fc += 1
                                        used_prop_names.add(_fresh_prop)
                                        _fresh_loc = _t_loc_chk.model_copy(deep=True)
                                        _fresh_loc.property_name = _fresh_prop
                                        if _fresh_loc.container is not None:
                                            _fresh_loc.container.has_text = _updated_row_text
                                        locators.append(_fresh_loc)
                                        loc_lookup[_fresh_prop] = _fresh_loc
                                        chk_assert = chk_assert.model_copy(deep=True)
                                        chk_assert.target_property = _fresh_prop
                                        if chk_assert.checkpoint is not None:
                                            chk_assert.checkpoint.target_node_or_container = _fresh_prop
                                    else:
                                        _skip_stale_chk = True
                                if not _skip_stale_chk:
                                    spec_flow.append(SpecCallIR(step_type="assertion", assertion=chk_assert))
                                    emitted_typed = True
                                    has_behavioral_assertion = True
                    continue

                if _using_legacy_snap_adapter or has_later_submit_or_nav or has_behavioral_assertion or _emitted_value_delta:
                    continue
                if not after_c.get("visible", True):
                    continue

                # 2. Select (combobox/listbox)
                if c_role in ("combobox", "listbox"):
                    new_s = str(after_c.get("dom_value") or "").strip()
                    old_s = str(before_c.get("dom_value") or "").strip()
                    if new_s and new_s != old_s:
                        s_prop = _reuse_or_alloc_cs_locator(after_c)
                        if s_prop:
                            sel_cp = AssertionCheckpoint(
                                step_id=f"step_{len(actions)}",
                                requirement_id="O1",
                                expected_state=f"Select '{acc_name or c_key}' has DOM value {new_s!r}",
                                target_node_or_container=s_prop,
                                assertion_type=AssertionKind.TO_HAVE_VALUE,
                                expected_value=new_s,
                                category=CheckpointCategory.WORKFLOW_OUTCOME,
                                evidence=f"ControlSnapshot select delta: {c_key}: {old_s!r} -> {new_s!r}",
                            )
                            spec_flow.append(
                                SpecCallIR(
                                    step_type="assertion",
                                    assertion=AssertionIR(
                                        obligation_id="O1",
                                        provenance=ProvenanceTag.EXPLICIT_INTENT,
                                        description=f"Verify select '{acc_name or c_key}' has value {new_s!r}",
                                        kind=AssertionKind.TO_HAVE_VALUE,
                                        target_property=s_prop,
                                        expected_value=new_s,
                                        checkpoint=sel_cp,
                                    ),
                                )
                            )
                            emitted_typed = True
                            _emitted_value_delta = True
                            has_behavioral_assertion = True
                    continue

                # 3. Value input (textbox/searchbox/spinbutton/slider)
                if c_role in ("textbox", "searchbox", "spinbutton", "slider"):
                    new_s = str(after_c.get("dom_value") or "").strip()
                    old_s = str(before_c.get("dom_value") or "").strip()
                    if new_s and new_s != old_s and new_s != "[FILLED]":
                        v_prop = _reuse_or_alloc_cs_locator(after_c)
                        if v_prop:
                            is_random = bool(_uuid_or_random_re.match(new_s))
                            val_cp = AssertionCheckpoint(
                                step_id=f"step_{len(actions)}",
                                requirement_id="O1",
                                expected_state=f"Input '{acc_name or c_key}' value updated from {old_s!r} to non-empty value",
                                target_node_or_container=v_prop,
                                assertion_type=AssertionKind.TO_HAVE_VALUE,
                                expected_value="/.+/" if is_random else new_s,
                                category=CheckpointCategory.WORKFLOW_OUTCOME,
                                evidence=f"ControlSnapshot value delta: {c_key}: {old_s!r} -> {new_s!r}",
                            )
                            spec_flow.append(
                                SpecCallIR(
                                    step_type="assertion",
                                    assertion=AssertionIR(
                                        obligation_id="O1",
                                        provenance=ProvenanceTag.EXPLICIT_INTENT,
                                        description=f"Verify {c_role} '{acc_name or c_key}' has value {new_s!r}",
                                        kind=AssertionKind.TO_HAVE_VALUE,
                                        target_property=v_prop,
                                        expected_value=None if is_random else new_s,
                                        expected_regex_pattern=".+" if is_random else None,
                                        expected_regex_flags="",
                                        checkpoint=val_cp,
                                    ),
                                )
                            )
                            emitted_typed = True
                            _emitted_value_delta = True
                            has_behavioral_assertion = True
            continue

        # Legacy fallback (only when after_control_states is empty and no behavioral assertion yet)
        if not has_behavioral_assertion and not has_later_submit_or_nav:
            b_vals = act.get("before_input_values") or {}
            a_vals = act.get("after_input_values") or {}
            if not isinstance(b_vals, dict) or not isinstance(a_vals, dict):
                continue
            changed_entry = None
            for k, new_v in a_vals.items():
                old_v = str(b_vals.get(k, "") or "")
                new_s = str(new_v or "").strip()
                if new_s and new_s != old_v and new_s != "[FILLED]" and new_s.lower() not in ("true", "false"):
                    changed_entry = (str(k), old_v, new_s)
                    break
            if changed_entry:
                f_key, old_v, new_s = changed_entry
                # Match existing textbox/input locator or snapshot node before falling back
                val_prop = None
                for loc in locators:
                    if loc.role in ("textbox", "searchbox", "spinbutton", "combobox") and (
                        not loc.value or f_key.lower() in loc.value.lower() or loc.value.lower() in f_key.lower()
                    ):
                        val_prop = loc.property_name
                        break
                if not val_prop:
                    _snap_input_nodes = [
                        n for n in parse_snapshot_nodes(str(final_snap or ""))
                        if n.get("role") in ("textbox", "searchbox", "spinbutton", "combobox")
                    ]
                    _matched_snap = next(
                        (
                            n for n in _snap_input_nodes
                            if n.get("name") and (f_key.lower() in n["name"].lower() or n["name"].lower() in f_key.lower())
                        ),
                        None,
                    )
                    _fb_role = (_matched_snap.get("role") if _matched_snap else None) or "textbox"
                    _fb_name = (_matched_snap.get("name") if _matched_snap else None) or None
                    val_prop = make_property_name(_fb_role, _fb_name or f_key or "generated_value", idx)
                    dup_c = 2
                    while val_prop in used_prop_names:
                        val_prop = f"{make_property_name(_fb_role, _fb_name or f_key or 'generated_value', idx)}{dup_c}"
                        dup_c += 1
                    used_prop_names.add(val_prop)
                    has_main_landmark = bool(
                        re.search(r"^\s*-\s*main\b", str(final_snap or ""), re.M)
                    ) if "final_snap" in locals() else False
                    if not has_main_landmark and actions:
                        has_main_landmark = bool(
                            re.search(r"^\s*-\s*main\b", str(actions[-1].get("after_snapshot") or ""), re.M)
                        )
                    if _fb_name:
                        locators.append(
                            LocatorChainIR(
                                property_name=val_prop,
                                role=_fb_role,
                                match_mode=MatchMode.EXACT,
                                value=_fb_name,
                                container=ContainerScopeIR(role="main", match_mode=MatchMode.NONE) if has_main_landmark else None,
                            )
                        )
                    else:
                        locators.append(
                            LocatorChainIR(
                                property_name=val_prop,
                                role=_fb_role,
                                match_mode=MatchMode.NONE if has_main_landmark else MatchMode.REGEX,
                                value=None if has_main_landmark else ".*",
                                nth_index=0,
                                container=ContainerScopeIR(role="main", match_mode=MatchMode.NONE) if has_main_landmark else None,
                            )
                        )
                    idx += 1
                is_random = bool(_uuid_or_random_re.match(new_s))
                val_cp = AssertionCheckpoint(
                    step_id=f"step_{len(actions)}",
                    requirement_id="O1",
                    expected_state=f"Input '{f_key}' value updated from {old_v!r} to non-empty value",
                    target_node_or_container=val_prop,
                    assertion_type=AssertionKind.TO_HAVE_VALUE,
                    expected_value="/.+/" if is_random else new_s,
                    category=CheckpointCategory.WORKFLOW_OUTCOME,
                    evidence=f"DOM input probe delta: {f_key}: {old_v!r} -> {new_s!r}",
                )
                spec_flow.append(
                    SpecCallIR(
                        step_type="assertion",
                        assertion=AssertionIR(
                            obligation_id="O1",
                            provenance=ProvenanceTag.EXPLICIT_INTENT,
                            description=f"Verify input '{f_key}' has generated value",
                            kind=AssertionKind.TO_HAVE_VALUE,
                            target_property=val_prop,
                            expected_value=None if is_random else new_s,
                            expected_regex_pattern=".+" if is_random else None,
                            expected_regex_flags="",
                            checkpoint=val_cp,
                        ),
                    )
                )
                has_behavioral_assertion = True
                break

    # v1.1.2 Fix 3: Ablatable dialog-outcome checkpoint when native JS dialog(s) are the observable workflow outcome
    if not has_behavioral_assertion:
        observed_dlg_msgs: list[str] = []
        for act in actions:
            if not isinstance(act, dict):
                continue
            for d_ev in (act.get("dialog_events") or []):
                if isinstance(d_ev, dict):
                    msg = str(d_ev.get("message") or "").strip()
                    if msg and msg not in observed_dlg_msgs:
                        observed_dlg_msgs.append(msg)
        if observed_dlg_msgs or any(s.kind == ActionKind.HANDLE_DIALOG for s in action_steps):
            target_dlg_msg = observed_dlg_msgs[-1] if observed_dlg_msgs else ""
            norm_dlg_regex = None
            if target_dlg_msg:
                # Normalize volatile tokens (UUIDs, ISO/slash dates, timestamps, numbers/IDs, weekday/month names)
                _tok_placeholders: list[tuple[str, str]] = []

                def _ph(rx: str) -> str:
                    tag = chr(ord("A") + (len(_tok_placeholders) % 26)) * 2 + chr(ord("A") + (len(_tok_placeholders) // 26))
                    key = f"__VRX{tag}__"
                    _tok_placeholders.append((key, rx))
                    return key

                _masked = target_dlg_msg
                _masked = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", lambda _: _ph(r"[0-9a-f-]+"), _masked, flags=re.I)
                _masked = re.sub(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b", lambda _: _ph(r"[\d/-]+"), _masked)
                _masked = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", lambda _: _ph(r"[\d:]+"), _masked)
                _masked = re.sub(r"\b(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|January|February|March|April|May|June|July|August|September|October|November|December)\b", lambda _: _ph(r"\w+"), _masked, flags=re.I)
                _masked = re.sub(r"\d+", lambda _: _ph(r"\d+"), _masked)
                _escaped = re.escape(_masked)
                _escaped = re.sub(r"(?:\\\s|\\n|\\r|\\t)+", r"\\s+", _escaped)
                for _k, _rx in _tok_placeholders:
                    _escaped = _escaped.replace(re.escape(_k), _rx)
                norm_dlg_regex = _escaped
            dlg_cp = AssertionCheckpoint(
                step_id=f"step_{len(actions)}",
                requirement_id="O1",
                expected_state=(
                    f"Handled native dialog message matching /{norm_dlg_regex}/i"
                    if norm_dlg_regex
                    else "Handled native browser dialog"
                ),
                target_node_or_container="dialogMessages",
                assertion_type=AssertionKind.TO_CONTAIN_DIALOG_MESSAGE,
                expected_value=target_dlg_msg or None,
                category=CheckpointCategory.WORKFLOW_OUTCOME,
                evidence=f"Observed native dialog(s): {observed_dlg_msgs[:3]}",
            )
            spec_flow.append(
                SpecCallIR(
                    step_type="assertion",
                    assertion=AssertionIR(
                        obligation_id="O1",
                        provenance=ProvenanceTag.EXPLICIT_INTENT,
                        description=(
                            f"Verify handled dialog message {target_dlg_msg!r}"
                            if target_dlg_msg
                            else "Verify native dialog was handled"
                        ),
                        kind=AssertionKind.TO_CONTAIN_DIALOG_MESSAGE,
                        expected_value=target_dlg_msg or None,
                        expected_regex_pattern=norm_dlg_regex,
                        expected_regex_flags="i",
                        checkpoint=dlg_cp,
                    ),
                )
            )
            has_behavioral_assertion = True
            assertion_added = True

    # Ensure at least one meaningful EXPLICIT_INTENT O1 behavioral DOM assertion exists (O2 readback must never shadow O1)
    _has_explicit_o1 = any(
        c.step_type == "assertion"
        and c.assertion is not None
        and c.assertion.obligation_id == "O1"
        and c.assertion.provenance == ProvenanceTag.EXPLICIT_INTENT
        for c in spec_flow
    )
    _o1_requested = bool(workflow_outcomes)
    if locators and (not has_behavioral_assertion or (_o1_requested and not _has_explicit_o1)):
        _substantive_roles = ("heading", "status", "alert", "paragraph", "text", "generic", "link", "cell")
        _act_labels_low = {
            (loc.value or "").lower()
            for loc in locators
            if loc.property_name in clicked_props and loc.value
        }
        _b_url, _a_url = _extract_before_after_urls(compact_trace, base_url)
        _url_transitioned = bool(
            _b_url and _a_url and _b_url.rstrip("/") != _a_url.rstrip("/")
        )
        _snaps_raw = compact_trace.get("snapshots")
        _first_snap = (
            list(_snaps_raw.values())[0]
            if isinstance(_snaps_raw, dict) and _snaps_raw
            else (_snaps_raw[0] if isinstance(_snaps_raw, list) and _snaps_raw else "")
        )
        _initial_baseline_snap = str(
            compact_trace.get("initial_snapshot")
            or _first_snap
            or (actions[0].get("before_snapshot") if actions and isinstance(actions[0], dict) else "")
            or ""
        )
        _baseline_role_texts = {
            (
                str(n.get("role") or "").strip().lower(),
                str(n.get("exact_text") or n.get("name") or "").strip().lower(),
            )
            for n in parse_snapshot_nodes(_initial_baseline_snap)
            if str(n.get("exact_text") or n.get("name") or "").strip()
        }
        _best_cand = None
        for pass_delta in (True, False):
            for c in sorted(
                causal_candidates,
                key=lambda x: (
                    0 if x.in_causal_delta else 1,
                    0 if re.search(r"\b(?:welcome|created|success(?:ful(?:ly)?)?|confirmed|thank(?:s|\s+you)?)\b", (x.exact_text or x.name or ""), re.I) else 1,
                    0 if x.role in ("heading", "status", "alert") else (2 if x.role == "link" else 1),
                ),
            ):
                if pass_delta and not c.in_causal_delta:
                    continue
                if c.role not in _substantive_roles:
                    continue
                # Upgrade 4 + v1.1.1 Fix 5: Ban ALL unchanged pre-action static text/heading nodes on same-URL workflows
                if not c.in_causal_delta and not _url_transitioned and c.role in ("heading", "paragraph", "text", "generic", "statictext"):
                    continue
                cand_txt = (c.exact_text or c.name or "").strip()
                if not cand_txt or not _is_valid_text_assertion_candidate(cand_txt):
                    continue
                if (c.role.lower(), cand_txt.lower()) in _baseline_role_texts:
                    continue
                if cand_txt.lower() in _act_labels_low:
                    continue
                if _is_static_nav_target(c.role, c.landmark_role, all_intent.lower()):
                    continue
                _best_cand = (c, cand_txt)
                break
            if _best_cand:
                break

        if _best_cand:
            c_node, c_txt = _best_cand
            c_role = c_node.role if c_node.role not in ("text", "generic", "paragraph") else None
            c_prop = make_property_name(c_role or "text", c_txt, idx)
            dup_c = 2
            while c_prop in used_prop_names:
                c_prop = f"{make_property_name(c_role or 'text', c_txt, idx)}{dup_c}"
                dup_c += 1
            used_prop_names.add(c_prop)
            c_scope = None
            if c_node.landmark_role and c_node.landmark_role in ("main", "dialog", "navigation", "region", "menu"):
                c_scope = ContainerScopeIR(role=c_node.landmark_role, match_mode=MatchMode.NONE)
            c_frames: list[FrameSelectorIR] = []
            _fb_act_frames = next((list(l.frames) for l in reversed(locators) if l.frames), [])
            if _fb_act_frames and c_txt:
                _, _fb_after_snap = _extract_before_after_snapshots(compact_trace)
                _snap_for_fb = str(_fb_after_snap or compact_trace.get("final_snapshot") or (actions[-1].get("after_snapshot") if actions else "") or "")
                _fb_indents: list[int] = []
                _fb_depth = 0
                for _fln in _snap_for_fb.splitlines():
                    _fstrip = _fln.lstrip()
                    if not _fstrip:
                        continue
                    _findent = len(_fln) - len(_fstrip)
                    while _fb_indents and _fb_indents[-1] >= _findent:
                        _fb_indents.pop()
                    if re.match(r"^-\s*iframe\b", _fstrip, re.I):
                        _fb_indents.append(_findent)
                        continue
                    if c_txt.lower() in _fstrip.lower():
                        _fb_depth = len(_fb_indents)
                        if _fb_depth > 0:
                            break
                if _fb_depth > 0:
                    c_frames = _fb_act_frames[:_fb_depth]
            locators.append(
                LocatorChainIR(
                    property_name=c_prop,
                    frames=c_frames,
                    role=c_role,
                    match_mode=MatchMode.EXACT if c_role else MatchMode.TEXT_EXACT,
                    value=c_node.name or c_txt if c_role else c_txt,
                    container=c_scope,
                )
            )
            idx += 1
            _is_async_wait_workflow = bool(
                re.search(r"\b(?:wait|async|asynchronous|ajax|delay|delayed|loading)\b", all_intent, re.I)
            )
            _fb_max_wait_ms = max((int(a.get("observed_wait_ms") or 0) for a in actions if isinstance(a, dict)), default=0)
            _fb_dyn_timeout_ms = (
                min(45_000, max(15_000, (int(-(-(_fb_max_wait_ms * 1.5) // 1000)) * 1000) + 5_000))
                if _fb_max_wait_ms > 0
                else (20_000 if _is_async_wait_workflow else None)
            )
            spec_flow.append(
                SpecCallIR(
                    step_type="assertion",
                    assertion=AssertionIR(
                        obligation_id="O1",
                        provenance=ProvenanceTag.EXPLICIT_INTENT,
                        description=f"Verify {c_txt} is displayed",
                        kind=AssertionKind.TO_HAVE_TEXT if c_role else AssertionKind.TO_CONTAIN_TEXT,
                        target_property=c_prop,
                        expected_value=c_txt,
                        observed_node_id=c_node.node_id,
                        timeout_ms=_fb_dyn_timeout_ms if c_node.in_causal_delta else None,
                    ),
                )
            )
            assertion_added = True
        else:
            # v1.2.1 Final Polish: Promote positive transient toast/snackbar events to O1 when no persistent delta exists
            _toast_cand = None
            for act in reversed(actions):
                if not isinstance(act, dict):
                    continue
                _t_events: list[dict] = []
                if isinstance(act.get("transient_events"), list):
                    _t_events.extend(act["transient_events"])
                _after_ren = str(act.get("after_rendered") or "")
                if "__QA_TRANSIENT_EVENTS__:" in _after_ren:
                    import json as _json_toast
                    for _tline in _after_ren.splitlines():
                        if _tline.startswith("__QA_TRANSIENT_EVENTS__:"):
                            try:
                                _parsed_ev = _json_toast.loads(_tline.split("__QA_TRANSIENT_EVENTS__:", 1)[1])
                                if isinstance(_parsed_ev, list):
                                    _t_events.extend(_parsed_ev)
                            except Exception:
                                pass
                for _ev in reversed(_t_events):
                    if not isinstance(_ev, dict):
                        continue
                    _t_txt = str(_ev.get("text") or "").strip()
                    _t_role = str(_ev.get("role") or "status").strip().lower()
                    if not _t_txt or not _is_valid_text_assertion_candidate(_t_txt):
                        continue
                    if re.search(r"\b(?:invalid|error|failed|required|must\s+be|already\s+exists|please\s+fill)\b", _t_txt, re.I):
                        continue
                    if _t_txt.lower() in _act_labels_low:
                        continue
                    if any((_rk, _t_txt.lower()) in _baseline_role_texts for _rk in (_t_role, "status", "alert", "text", "generic")):
                        continue
                    _toast_cand = (_t_role, _t_txt)
                    break
                if _toast_cand:
                    break
            if _toast_cand:
                _t_role, _t_txt = _toast_cand
                _t_prop = make_property_name("text", _t_txt, idx)
                dup_t = 2
                while _t_prop in used_prop_names:
                    _t_prop = f"{make_property_name('text', _t_txt, idx)}{dup_t}"
                    dup_t += 1
                used_prop_names.add(_t_prop)
                locators.append(
                    LocatorChainIR(
                        property_name=_t_prop,
                        role=None,
                        match_mode=MatchMode.TEXT_SUBSTRING,
                        value=_t_txt,
                    )
                )
                idx += 1
                spec_flow.append(
                    SpecCallIR(
                        step_type="assertion",
                        assertion=AssertionIR(
                            obligation_id="O1",
                            provenance=ProvenanceTag.EXPLICIT_INTENT,
                            description=f"Verify transient confirmation '{_t_txt}' is displayed",
                            kind=AssertionKind.TO_CONTAIN_TEXT,
                            target_property=_t_prop,
                            expected_value=_t_txt,
                            checkpoint=AssertionCheckpoint(
                                step_id=f"step_{len(actions) + 1}",
                                requirement_id="O1",
                                expected_state=f"Verify {_t_txt} is displayed",
                                target_node_or_container=_t_txt,
                                assertion_type=AssertionKind.TO_CONTAIN_TEXT,
                                expected_value=_t_txt,
                                category=CheckpointCategory.WORKFLOW_OUTCOME,
                                evidence=f"Transient toast/snackbar observed: {_t_txt}",
                            ),
                        ),
                    )
                )
                assertion_added = True

    if not assertion_added:

        if rejected_explicit_assertions > 0:
            raise IRCompilationError(
                "All explicit assertions were rejected as vacuous self-assertions or static navigation assertions"
            )

        before_url, after_url = _extract_before_after_urls(compact_trace, base_url)
        b_parts = urlsplit(before_url)
        a_parts = urlsplit(after_url)
        nav_changed = (a_parts.path, a_parts.query, a_parts.fragment) != (b_parts.path, b_parts.query, b_parts.fragment)
        target_url = after_url if nav_changed else (after_url or base_url)
        target_path = urlsplit(target_url).path or "/"
        url_prov = ProvenanceTag.EXPLICIT_INTENT if (nav_changed and target_path not in ("", "/")) else ProvenanceTag.OBSERVED_OUTCOME

        spec_flow.append(

            SpecCallIR(

                step_type="assertion",

                assertion=AssertionIR(

                    obligation_id="O1",

                    provenance=url_prov,

                    description="Verify navigated destination URL" if nav_changed else "Verify page URL loaded",

                    kind=AssertionKind.TO_HAVE_URL,

                    expected_regex_pattern=re.escape(target_path) if target_url.startswith(("http://", "https://")) else None,

                    expected_regex_flags="i",

                    expected_value=None if target_url.startswith(("http://", "https://")) else target_url,

                ),

            )

        )



    clean_title = re.sub(r"[\r\n\t]+", " ", test_title).strip()

    clean_title = re.sub(r"\s+", " ", clean_title)

    if len(clean_title) > 120:

        clean_title = clean_title[:117] + "..."



    # ── Deduplication Pass: Locators & Readback Assertions ─────────────────────
    loc_by_prop = {l.property_name: l for l in locators}

    # 1. Suppress redundant OBSERVED_OUTCOME readback assertions when EXPLICIT_INTENT already verifies text
    explicit_verified_texts: set[str] = set()
    for call in spec_flow:
        if call.step_type == "assertion" and call.assertion:
            a = call.assertion
            if a.provenance == ProvenanceTag.EXPLICIT_INTENT:
                if a.expected_value:
                    explicit_verified_texts.add(a.expected_value.strip().lower())
                if a.target_property and a.target_property in loc_by_prop:
                    v = loc_by_prop[a.target_property].value
                    if v:
                        explicit_verified_texts.add(v.strip().lower())

    filtered_spec_flow: list[SpecCallIR] = []
    for call in spec_flow:
        if call.step_type == "assertion" and call.assertion:
            a = call.assertion
            if a.provenance == ProvenanceTag.OBSERVED_OUTCOME and a.kind in (
                AssertionKind.TO_BE_VISIBLE, AssertionKind.TO_HAVE_TEXT, AssertionKind.TO_CONTAIN_TEXT
            ):
                target_val = (
                    a.expected_value
                    or (loc_by_prop.get(a.target_property).value if a.target_property and a.target_property in loc_by_prop else None)
                    or ""
                ).strip().lower()
                if target_val and any(target_val == ev or target_val in ev for ev in explicit_verified_texts):
                    # Redundant readback assertion suppressed
                    continue
        filtered_spec_flow.append(call)

    # ── Observed Entity Binding (Reject Generic Chrome Headings as Workflow Outcomes) ──
    _snaps_raw = compact_trace.get("snapshots") if isinstance(compact_trace, dict) else None
    _snaps_vals = list(_snaps_raw.values()) if isinstance(_snaps_raw, dict) else (_snaps_raw if isinstance(_snaps_raw, list) else [])
    _final_snap_str = str(_snaps_vals[-1]) if _snaps_vals else (
        str(actions[-1].get("after_snapshot") or actions[-1].get("before_snapshot") or "") if actions else ""
    )
    _final_snap_low = _final_snap_str.lower()
    _observed_entities: list[str] = []
    for _act in actions:
        if not isinstance(_act, dict):
            continue
        _tgt = _act.get("target") or {}
        _t_name = str(_tgt.get("name") or "").strip().lower()
        _c_dict = _tgt.get("container") if isinstance(_tgt.get("container"), dict) else {}
        _anchor = str(_tgt.get("container_anchor_text") or _c_dict.get("anchor") or "").strip()
        if _anchor and len(_anchor) >= 3 and _anchor.lower() not in _GENERIC_CHROME_OUTCOME_LABELS:
            if _anchor.lower() in _final_snap_low and _anchor not in _observed_entities:
                _observed_entities.append(_anchor)
        elif re.search(r"\b(?:add|select|cart)\b", _t_name) and _anchor and _anchor not in _observed_entities:
            if _anchor.lower() in _final_snap_low:
                _observed_entities.append(_anchor)
    for _qm in re.findall(r"""["']([^"'\n]{3,80})["']""", all_intent or ""):
        _q_clean = _qm.strip()
        if (
            _q_clean
            and _q_clean.lower() not in _GENERIC_CHROME_OUTCOME_LABELS
            and not re.search(r"(?:standard_user|secret_sauce|password|username|^\d+$)", _q_clean, re.I)
            and _q_clean.lower() in _final_snap_low
            and _q_clean not in _observed_entities
        ):
            _observed_entities.append(_q_clean)

    if _observed_entities:
        _primary_entity = _observed_entities[0]
        # Structurally inspect tables in final snapshot via AXTreeParser (handles unnamed rows & rowgroups)
        from agents.flow_explorer import AXTreeParser as _IrAXTreeParser

        _header_row_tokens: set[str] = set()
        _entity_data_row_found = False
        _entity_row_numeric_vals: list[str] = []

        def _collect_node_texts(_n) -> list[str]:
            _out: list[str] = []
            _t = (getattr(_n, "effective_name", None) or getattr(_n, "name", "") or getattr(_n, "inline_text", "") or "").strip()
            if _t:
                _out.append(_t)
            for _ch in getattr(_n, "children", []) or []:
                _out.extend(_collect_node_texts(_ch))
            return _out

        def _find_rows_in_table(_tbl) -> list:
            _rows = []
            for _ch in getattr(_tbl, "children", []) or []:
                _r = (getattr(_ch, "role", "") or "").strip().lower()
                if _r == "row":
                    _rows.append(_ch)
                elif _r == "rowgroup":
                    _rows.extend(_find_rows_in_table(_ch))
            return _rows

        def _walk_tables(_n) -> None:
            nonlocal _entity_data_row_found
            _r = (getattr(_n, "role", "") or "").strip().lower()
            if _r == "table":
                _rows = _find_rows_in_table(_n)
                if len(_rows) >= 2:
                    # Row 0 is the structural table header row even when its cells use role="cell"
                    for _ht in _collect_node_texts(_rows[0]):
                        _header_row_tokens.add(_ht.strip().lower())
                        for _w in _ht.split():
                            if len(_w.strip()) >= 3:
                                _header_row_tokens.add(_w.strip().lower())
                    for _dr in _rows[1:]:
                        _dr_texts = _collect_node_texts(_dr)
                        _dr_joined = " ".join(_dr_texts)
                        if _primary_entity.lower() in _dr_joined.lower():
                            _entity_data_row_found = True
                            for _dt in _dr_texts:
                                if _primary_entity.lower() in _dt.lower():
                                    continue
                                if re.fullmatch(r"[1-9]\d*", _dt.strip()):
                                    if _dt.strip() not in _entity_row_numeric_vals:
                                        _entity_row_numeric_vals.append(_dt.strip())
                elif len(_rows) == 1:
                    _dr_texts = _collect_node_texts(_rows[0])
                    if _primary_entity.lower() in " ".join(_dr_texts).lower():
                        _entity_data_row_found = True
                        for _dt in _dr_texts:
                            if _primary_entity.lower() not in _dt.lower() and re.fullmatch(r"[1-9]\d*", _dt.strip()):
                                if _dt.strip() not in _entity_row_numeric_vals:
                                    _entity_row_numeric_vals.append(_dt.strip())
            for _ch in getattr(_n, "children", []) or []:
                _walk_tables(_ch)

        for _root in _IrAXTreeParser().parse(_final_snap_str):
            _walk_tables(_root)

        def _is_header_or_chrome_assertion(_a: AssertionIR) -> bool:
            _loc_obj = loc_by_prop.get(_a.target_property) if _a.target_property else None
            if _loc_obj and (_loc_obj.role or "").strip().lower() in _STRUCTURAL_HEADER_ROLES:
                return True
            _val_txt = (_a.expected_value or (_loc_obj.value if _loc_obj else "") or "").strip().lower()
            if _val_txt in _GENERIC_CHROME_OUTCOME_LABELS:
                return True
            if _loc_obj and (_loc_obj.role or "").strip().lower() == "cell" and _val_txt in _header_row_tokens and _primary_entity.lower() not in _val_txt:
                return True
            return False

        _has_generic_only = False
        _has_entity_assert = False
        for _call in filtered_spec_flow:
            if _call.step_type == "assertion" and _call.assertion and _call.assertion.kind != AssertionKind.TO_HAVE_URL:
                _a = _call.assertion
                _val_txt = (
                    _a.expected_value
                    or (loc_by_prop.get(_a.target_property).value if _a.target_property and _a.target_property in loc_by_prop else "")
                    or ""
                ).strip().lower()
                if _primary_entity.lower() in _val_txt:
                    _has_entity_assert = True
                if _is_header_or_chrome_assertion(_a):
                    _has_generic_only = True
        if _has_generic_only and not _has_entity_assert:
            # Drop generic chrome / structural header assertions and bind O1 to the concrete observed entity
            _new_flow: list[SpecCallIR] = []
            for _call in filtered_spec_flow:
                if _call.step_type == "assertion" and _call.assertion and _call.assertion.kind != AssertionKind.TO_HAVE_URL:
                    if _is_header_or_chrome_assertion(_call.assertion):
                        continue
                _new_flow.append(_call)
            filtered_spec_flow = _new_flow

            _ent_prop = make_property_name("text", _primary_entity, idx)
            _dup_e = 2
            while _ent_prop in used_prop_names:
                _ent_prop = f"{make_property_name('text', _primary_entity, idx)}{_dup_e}"
                _dup_e += 1
            used_prop_names.add(_ent_prop)
            _ent_container = (
                ContainerScopeIR(role="row", match_mode=MatchMode.NONE, has_text=_primary_entity)
                if _entity_data_row_found
                else None
            )
            _ent_loc = LocatorChainIR(
                property_name=_ent_prop,
                match_mode=MatchMode.TEXT_SUBSTRING,
                value=_primary_entity,
                container=_ent_container,
                nth_index=0,
            )
            locators.append(_ent_loc)
            loc_by_prop[_ent_prop] = _ent_loc
            idx += 1
            filtered_spec_flow.append(
                SpecCallIR(
                    step_type="assertion",
                    assertion=AssertionIR(
                        obligation_id="O1",
                        provenance=ProvenanceTag.EXPLICIT_INTENT,
                        description=f"Verify observed entity {_primary_entity!r} is displayed in destination view",
                        kind=AssertionKind.TO_CONTAIN_TEXT,
                        target_property=_ent_prop,
                        expected_value=_primary_entity,
                        checkpoint=AssertionCheckpoint(
                            step_id=f"step_{len(actions)}",
                            requirement_id="O1",
                            expected_state=f"Entity {_primary_entity!r} present in destination view",
                            target_node_or_container=f"row[{_primary_entity}]" if _ent_container else _primary_entity,
                            assertion_type=AssertionKind.TO_CONTAIN_TEXT,
                            expected_value=_primary_entity,
                            category=CheckpointCategory.WORKFLOW_OUTCOME,
                            evidence=f"Observed entity {_primary_entity!r} in final destination snapshot",
                        ),
                    ),
                )
            )
            # If workflow requests quantity/price verification and the entity data row has a numeric value, bind BUSINESS_INVARIANT
            if _ent_container is not None and _entity_row_numeric_vals and re.search(r"\b(?:quantit(?:y|ies)|qty|price|total)\b", all_intent, re.I):
                _qty_val = _entity_row_numeric_vals[0]
                _row_prop = make_property_name("text", f"{_primary_entity} quantity", idx)
                _dup_r = 2
                while _row_prop in used_prop_names:
                    _row_prop = f"{make_property_name('text', f'{_primary_entity} quantity', idx)}{_dup_r}"
                    _dup_r += 1
                used_prop_names.add(_row_prop)
                _row_loc = LocatorChainIR(
                    property_name=_row_prop,
                    match_mode=MatchMode.TEXT_EXACT,
                    value=_qty_val,
                    container=ContainerScopeIR(role="row", match_mode=MatchMode.NONE, has_text=_primary_entity),
                    nth_index=0,
                )
                locators.append(_row_loc)
                loc_by_prop[_row_prop] = _row_loc
                idx += 1
                filtered_spec_flow.append(
                    SpecCallIR(
                        step_type="assertion",
                        assertion=AssertionIR(
                            obligation_id="O1",
                            provenance=ProvenanceTag.EXPLICIT_INTENT,
                            description=f"Verify observed quantity {_qty_val!r} for {_primary_entity!r}",
                            kind=AssertionKind.TO_CONTAIN_TEXT,
                            target_property=_row_prop,
                            expected_value=_qty_val,
                            checkpoint=AssertionCheckpoint(
                                step_id=f"step_{len(actions)}",
                                requirement_id="O1",
                                expected_state=f"Quantity {_qty_val!r} displayed for {_primary_entity!r}",
                                target_node_or_container=f"row[{_primary_entity}]",
                                assertion_type=AssertionKind.TO_CONTAIN_TEXT,
                                expected_value=_qty_val,
                                category=CheckpointCategory.BUSINESS_INVARIANT,
                                evidence=f"Observed numeric value {_qty_val!r} in destination data row for {_primary_entity!r}",
                            ),
                        ),
                    )
                )

    # ── Interleaved Workflow Assertion Checkpoints (Multi-Phase State Transitions) ──
    if len(methods) == 1 and methods[0].method_name == "executeWorkflow" and len(actions) >= 2 and action_steps:
        _step_cursor = 0
        _created_payloads: list[str] = []
        _interleaved_points: list[tuple[int, AssertionIR]] = []
        _is_auth_trace = bool(
            re.search(r"\b(?:log\s*in|sign\s*in|authenticate)\b", all_intent, re.I)
            or any(
                st.kind == ActionKind.FILL
                and any(k in (st.target_property or "").lower() for k in ("password", "username", "passcode", "pin"))
                for st in action_steps
            )
        )
        for _r_idx, _raw_act in enumerate(actions):
            if _step_cursor >= len(action_steps) or not isinstance(_raw_act, dict):
                break
            _act_obj = _raw_act.get("action")
            _act_name = (
                _act_obj.get("action") if isinstance(_act_obj, dict) else str(_act_obj or "")
            ).strip().lower()
            _is_type_submit = bool(
                _raw_act.get("submit")
                or (_act_obj.get("submit") if isinstance(_act_obj, dict) else False)
            )
            _consumed = 1
            if _act_name in ("wait_for", "wait", "snapshot", "reload", "navigate"):
                _consumed = 0
            elif (
                _act_name == "type"
                and _is_type_submit
                and _step_cursor + 1 < len(action_steps)
                and action_steps[_step_cursor].kind == ActionKind.FILL
                and action_steps[_step_cursor + 1].kind == ActionKind.PRESS
            ):
                _consumed = 2
            _step_slice = action_steps[_step_cursor : _step_cursor + _consumed]
            _step_end = _step_cursor + _consumed
            _step_cursor = _step_end

            _b_snap = str(_raw_act.get("before_snapshot") or (_snaps_vals[_r_idx] if _r_idx < len(_snaps_vals) else "") or "")
            _a_snap = str(_raw_act.get("after_snapshot") or (_snaps_vals[_r_idx + 1] if (_r_idx + 1) < len(_snaps_vals) else "") or "")
            _b_url = str(_raw_act.get("before_url") or "")
            _a_url = str(_raw_act.get("after_url") or "")
            _tgt = _raw_act.get("target") or {}
            _tgt_role = str(_tgt.get("role") or "").strip().lower()
            _tgt_name = str(_tgt.get("name") or "").strip()

            # 1. Payload creation checkpoint (submitted payload or newly rendered listitem/row, not plain form-field typing)
            _is_fill_or_submit_press = bool(
                _step_slice
                and (
                    _step_slice[0].kind == ActionKind.FILL
                    or (
                        _step_slice[0].kind == ActionKind.PRESS
                        and _step_end >= 2
                        and action_steps[_step_end - 2].kind == ActionKind.FILL
                    )
                )
            )
            if not _is_auth_trace and _is_fill_or_submit_press:
                _f_val = (
                    (_step_slice[0].default_test_value or "").strip()
                    if _step_slice[0].kind == ActionKind.FILL
                    else (action_steps[_step_end - 2].default_test_value or "").strip()
                )
                _submitted_or_rendered = (
                    _consumed == 2
                    or _step_slice[0].kind == ActionKind.PRESS
                    or bool(re.search(rf"-\s+(?:listitem|row|cell)\b[^\n]*{re.escape(_f_val)}", _a_snap, re.I))
                )
                _already_in_b = (
                    _f_val.lower() in _b_snap.lower()
                    if _step_slice[0].kind == ActionKind.FILL
                    else bool(re.search(rf"-\s+(?:listitem|row|cell|text)\b[^\n]*{re.escape(_f_val)}", _b_snap, re.I))
                )
                if _submitted_or_rendered and len(_f_val) >= 4 and not _already_in_b and _f_val.lower() in _a_snap.lower():
                    _created_payloads.append(_f_val)
                    _cp_prop = make_property_name("text", f"created {_f_val}", idx)
                    _dup_cp = 2
                    while _cp_prop in used_prop_names:
                        _cp_prop = f"{make_property_name('text', f'created {_f_val}', idx)}{_dup_cp}"
                        _dup_cp += 1
                    used_prop_names.add(_cp_prop)
                    _cp_loc = LocatorChainIR(
                        property_name=_cp_prop,
                        match_mode=MatchMode.TEXT_SUBSTRING,
                        value=_f_val,
                        nth_index=0,
                    )
                    locators.append(_cp_loc)
                    loc_by_prop[_cp_prop] = _cp_loc
                    idx += 1
                    _interleaved_points.append((
                        _step_end,
                        AssertionIR(
                            obligation_id="O1",
                            provenance=ProvenanceTag.EXPLICIT_INTENT,
                            description=f"Verify created item {_f_val!r} is visible",
                            kind=AssertionKind.TO_BE_VISIBLE,
                            target_property=_cp_prop,
                            expected_value=_f_val,
                            checkpoint=AssertionCheckpoint(
                                step_id=f"step_{_r_idx + 1}",
                                requirement_id="O1",
                                expected_state=f"Created payload {_f_val!r} is visible",
                                target_node_or_container=_f_val,
                                assertion_type=AssertionKind.TO_BE_VISIBLE,
                                expected_value=_f_val,
                                category=CheckpointCategory.WORKFLOW_OUTCOME,
                                evidence=f"Payload {_f_val!r} appeared in snapshot after step {_r_idx + 1}",
                            ),
                        ),
                    ))
                    continue

            # 2. Consume pre-computed ControlSnapshot toggle delta (single source of truth; no regex pass)
            _cs_toggle_assert = _cs_toggle_by_action.get(_r_idx)
            if _cs_toggle_assert is not None:
                _chk_step_end = _step_end
                if not (_step_slice and _step_slice[0].target_property == _cs_toggle_assert.target_property):
                    for _si, _st in enumerate(action_steps):
                        if (
                            _st.kind in (ActionKind.CLICK, ActionKind.CHECK, ActionKind.UNCHECK)
                            and _st.target_property == _cs_toggle_assert.target_property
                        ):
                            _chk_step_end = _si + 1
                            break
                _interleaved_points.append((_chk_step_end, _cs_toggle_assert))
                continue

            # 3. Filter/view transition checkpoint (filtered view preserves matching created item)
            if (
                _created_payloads
                and _tgt_role in ("link", "tab")
                and _a_url != _b_url
                and not re.search(r"\b(?:delete|remove|clear|save|submit)\b", _tgt_name, re.I)
            ):
                _p_val = _created_payloads[-1]
                if _p_val.lower() in _a_snap.lower():
                    _flt_prop = make_property_name("text", f"filtered {_p_val}", idx)
                    _dup_f = 2
                    while _flt_prop in used_prop_names:
                        _flt_prop = f"{make_property_name('text', f'filtered {_p_val}', idx)}{_dup_f}"
                        _dup_f += 1
                    used_prop_names.add(_flt_prop)
                    _flt_loc = LocatorChainIR(
                        property_name=_flt_prop,
                        match_mode=MatchMode.TEXT_SUBSTRING,
                        value=_p_val,
                        nth_index=0,
                    )
                    locators.append(_flt_loc)
                    loc_by_prop[_flt_prop] = _flt_loc
                    idx += 1
                    _interleaved_points.append((
                        _step_end,
                        AssertionIR(
                            obligation_id="O1",
                            provenance=ProvenanceTag.STATE_TRANSITION,
                            description=f"Verify {_p_val!r} remains visible after {_tgt_name!r} filter",
                            kind=AssertionKind.TO_BE_VISIBLE,
                            target_property=_flt_prop,
                            expected_value=_p_val,
                            checkpoint=AssertionCheckpoint(
                                step_id=f"step_{_r_idx + 1}",
                                requirement_id="O1",
                                expected_state=f"Filtered view retains {_p_val!r}",
                                target_node_or_container=_p_val,
                                assertion_type=AssertionKind.TO_BE_VISIBLE,
                                expected_value=_p_val,
                                category=CheckpointCategory.STATE_TRANSITION,
                                evidence=f"URL transitioned {_b_url} -> {_a_url} with {_p_val!r} visible",
                            ),
                        ),
                    ))
                    continue

            # 4. Delete/remove checkpoint (previously created payload disappears from after_snapshot)
            if _created_payloads and _act_name == "click":
                _p_val = _created_payloads[-1]
                if _p_val.lower() in _b_snap.lower() and _p_val.lower() not in _a_snap.lower():
                    _del_prop = make_property_name("text", f"removed {_p_val}", idx)
                    _dup_d = 2
                    while _del_prop in used_prop_names:
                        _del_prop = f"{make_property_name('text', f'removed {_p_val}', idx)}{_dup_d}"
                        _dup_d += 1
                    used_prop_names.add(_del_prop)
                    _del_loc = LocatorChainIR(
                        property_name=_del_prop,
                        match_mode=MatchMode.TEXT_SUBSTRING,
                        value=_p_val,
                        nth_index=0,
                    )
                    locators.append(_del_loc)
                    loc_by_prop[_del_prop] = _del_loc
                    idx += 1
                    _interleaved_points.append((
                        _step_end,
                        AssertionIR(
                            obligation_id="O1",
                            provenance=ProvenanceTag.EXPLICIT_INTENT,
                            description=f"Verify deleted item {_p_val!r} is no longer visible",
                            kind=AssertionKind.NOT_TO_BE_VISIBLE,
                            target_property=_del_prop,
                            expected_value=_p_val,
                            checkpoint=AssertionCheckpoint(
                                step_id=f"step_{_r_idx + 1}",
                                requirement_id="O1",
                                expected_state=f"Deleted payload {_p_val!r} removed from view",
                                target_node_or_container=_p_val,
                                assertion_type=AssertionKind.NOT_TO_BE_VISIBLE,
                                expected_value=_p_val,
                                category=CheckpointCategory.WORKFLOW_OUTCOME,
                                evidence=f"Payload {_p_val!r} disappeared from snapshot after step {_r_idx + 1}",
                            ),
                        ),
                    ))
                    continue

            # 5. Intermediate URL-transition checkpoint (prevents race conditions before subsequent actions)
            if not _is_auth_trace and _step_end < len(action_steps) and _b_url and _a_url and _a_url != _b_url:
                _b_up = urlparse(_b_url)
                _a_up = urlparse(_a_url)
                if (_a_up.path, _a_up.query) != (_b_up.path, _b_up.query):
                    _r_target = _a_up.path or "/"
                    if _a_up.query and _a_up.query != _b_up.query and len(_a_up.query) <= 80 and not re.search(r"(?:token|session|csrf|auth|sig)=", _a_up.query, re.I):
                        _r_target = f"{_r_target}?{_a_up.query}"
                    _interleaved_points.append((
                        _step_end,
                        AssertionIR(
                            obligation_id="O2",
                            provenance=ProvenanceTag.STATE_TRANSITION,
                            description=f"Verify navigated to {_r_target}",
                            kind=AssertionKind.TO_HAVE_URL,
                            expected_regex_pattern=re.escape(_r_target),
                            expected_regex_flags="i",
                            checkpoint=AssertionCheckpoint(
                                step_id=f"step_{_r_idx + 1}",
                                requirement_id="O2",
                                expected_state=f"Navigated to {_r_target}",
                                target_node_or_container=_r_target,
                                assertion_type=AssertionKind.TO_HAVE_URL,
                                expected_value=_r_target,
                                category=CheckpointCategory.STATE_TRANSITION,
                                evidence=f"URL transitioned {_b_url} -> {_a_url} before subsequent actions",
                            ),
                        ),
                    ))
                    continue

        _has_interleaved_nav = any(_cp.kind == AssertionKind.TO_HAVE_URL for _, _cp in _interleaved_points)
        if len(_interleaved_points) >= 2 or _has_interleaved_nav:
            # Split executeWorkflow into phase POM methods and interleave checkpoint assertions
            _phase_methods: list[PomMethodIR] = []
            _new_spec_flow: list[SpecCallIR] = [SpecCallIR(step_type="goto", url_path=base_url)]
            _prev_idx = 0
            for _p_num, (_end_idx, _cp_assert) in enumerate(_interleaved_points, start=1):
                _chunk = action_steps[_prev_idx:_end_idx]
                if _chunk:
                    _m_name = f"executeStep{_p_num}"
                    _phase_methods.append(PomMethodIR(method_name=_m_name, params=[], steps=_chunk))
                    _new_spec_flow.append(SpecCallIR(step_type="pom_call", pom_method=_m_name))
                _new_spec_flow.append(SpecCallIR(step_type="assertion", assertion=_cp_assert))
                _prev_idx = _end_idx
            if _prev_idx < len(action_steps):
                _tail_name = f"executeStep{len(_phase_methods) + 1}"
                _phase_methods.append(PomMethodIR(method_name=_tail_name, params=[], steps=action_steps[_prev_idx:]))
                _new_spec_flow.append(SpecCallIR(step_type="pom_call", pom_method=_tail_name))
                # Preserve final destination assertions after trailing workflow steps (dedup already interleaved toggles)
                _interleaved_keys = {
                    (_cp.kind, _cp.target_property, _cp.negated)
                    for _, _cp in _interleaved_points
                }
                for _orig_call in filtered_spec_flow:
                    if _orig_call.step_type == "assertion" and _orig_call.assertion:
                        _oa = _orig_call.assertion
                        if (_oa.kind, _oa.target_property, _oa.negated) not in _interleaved_keys:
                            _new_spec_flow.append(_orig_call)
            methods = _phase_methods
            filtered_spec_flow = _new_spec_flow

    # Attach structured AssertionCheckpoint metadata to any assertion that does not yet carry one
    _all_checkpoints: list[AssertionCheckpoint] = []
    for _c_idx, _call in enumerate(filtered_spec_flow, start=1):
        if _call.step_type == "assertion" and _call.assertion:
            _a = _call.assertion
            if _a.checkpoint is None:
                _cat = (
                    CheckpointCategory.STATE_TRANSITION
                    if _a.kind == AssertionKind.TO_HAVE_URL or _a.provenance == ProvenanceTag.STATE_TRANSITION
                    else (
                        CheckpointCategory.WORKFLOW_OUTCOME
                        if _a.provenance == ProvenanceTag.EXPLICIT_INTENT
                        else CheckpointCategory.ACTION_ECHO
                    )
                )
                _t_desc = (
                    (loc_by_prop[_a.target_property].value or _a.target_property)
                    if _a.target_property and _a.target_property in loc_by_prop
                    else (_a.expected_regex_pattern or _a.expected_value or "page")
                )
                _a.checkpoint = AssertionCheckpoint(
                    step_id=f"step_{_c_idx}",
                    requirement_id=_a.obligation_id,
                    expected_state=_a.description,
                    target_node_or_container=str(_t_desc),
                    assertion_type=_a.kind,
                    expected_value=_a.expected_value or _a.expected_regex_pattern,
                    category=_cat,
                    evidence=_a.description,
                )
            _all_checkpoints.append(_a.checkpoint)

    # Disambiguate any un-scoped role+name locator that has >1 match in final snapshot (satisfies AST Rule 12)
    _snaps_raw = compact_trace.get("snapshots") if isinstance(compact_trace, dict) else None
    _snaps_vals = list(_snaps_raw.values()) if isinstance(_snaps_raw, dict) else (_snaps_raw if isinstance(_snaps_raw, list) else [])
    if _snaps_vals:
        _final_snap_nodes = parse_snapshot_nodes(str(_snaps_vals[-1]))
        _role_name_counts = Counter(
            ((n.get("role") or "").strip().lower(), (n.get("name") or "").strip().lower())
            for n in _final_snap_nodes
            if n.get("role") and n.get("name")
        )
        for _loc in locators:
            if _loc.nth_index is None and _loc.container is None and _loc.role and _loc.value:
                if _role_name_counts.get((_loc.role.strip().lower(), _loc.value.strip().lower()), 0) > 1:
                    _loc.nth_index = 0

    # 2. Deduplicate Page Object locators on (role, normalized_name, container_scope, match_mode, nth_index, frames)
    def _locator_sig(l: LocatorChainIR):
        cnt_sig = None
        if l.container:
            cnt_sig = (
                l.container.role,
                (l.container.name or "").strip().lower(),
                l.container.match_mode.value if hasattr(l.container.match_mode, "value") else str(l.container.match_mode),
                (l.container.has_text or "").strip().lower(),
            )
        frm_sig = tuple((f.title, f.name, f.url_substring, f.selector) for f in l.frames)
        val_norm = (l.value or "").strip().lower()
        return (
            (l.role or "").strip().lower(),
            val_norm,
            cnt_sig,
            l.match_mode.value if hasattr(l.match_mode, "value") else str(l.match_mode),
            l.nth_index,
            frm_sig,
        )

    seen_sigs: dict[tuple, str] = {}
    alias_map: dict[str, str] = {}
    deduped_locators: list[LocatorChainIR] = []

    for l in locators:
        sig = _locator_sig(l)
        if sig in seen_sigs:
            canonical_name = seen_sigs[sig]
            alias_map[l.property_name] = canonical_name
        else:
            seen_sigs[sig] = l.property_name
            deduped_locators.append(l)

    for m in methods:
        for st in m.steps:
            if st.target_property in alias_map:
                st.target_property = alias_map[st.target_property]
            if st.destination_property and st.destination_property in alias_map:
                st.destination_property = alias_map[st.destination_property]

    for call in filtered_spec_flow:
        if call.assertion and call.assertion.target_property in alias_map:
            call.assertion.target_property = alias_map[call.assertion.target_property]

    # Prune unreferenced locators
    used_props = {st.target_property for m in methods for st in m.steps}
    for m in methods:
        for st in m.steps:
            if st.destination_property:
                used_props.add(st.destination_property)
    for call in filtered_spec_flow:
        if call.assertion and call.assertion.target_property:
            used_props.add(call.assertion.target_property)
    final_locators = [l for l in deduped_locators if l.property_name in used_props]
    if not final_locators and deduped_locators:
        final_locators = deduped_locators

    # v1.2 Step 3: Bind typed unique_value & external_fixture runtime variables across module trace
    _final_loc_by_prop = {l.property_name: l for l in final_locators}
    _reg_context_haystack = " ".join([
        all_intent,
        base_url,
        str(compact_trace.get("initial_snapshot") or "")[:2000],
        " ".join(
            str((a.get("target") or {}).get("name") or "")
            for a in actions
            if isinstance(a, dict)
        ),
    ])
    _is_registration_ctx = bool(
        re.search(
            r"\b(?:register|sign\s*up|create\s+account|new\s+account|create\s+user|join|enroll)\b",
            _reg_context_haystack,
            re.I,
        )
    )
    _EXTERNAL_FIXTURE_PATTERNS = (
        (r"\b(?:otp|one[- ]time|2fa|mfa|verification\s*code|auth\s*code)\b", "otpCode", "QA_OTP_CODE"),
        (r"\b(?:api\s*key|secret\s*key|access\s*token)\b", "apiKey", "QA_API_KEY"),
        (r"\b(?:promo\s*code|coupon(?:\s*code)?|voucher)\b", "promoCode", "QA_PROMO_CODE"),
    )
    runtime_vars: list[RuntimeVarIR] = []
    _used_var_names: set[str] = set()
    _value_to_var: dict[str, str] = {}
    _var_source_map: dict[str, ValueSourceKind] = {}

    def _alloc_var_name(base_name: str) -> str:
        cand = base_name
        n = 2
        while cand in _used_var_names:
            cand = f"{base_name}{n}"
            n += 1
        _used_var_names.add(cand)
        return cand

    for _m in methods:
        for _st in _m.steps:
            if _st.kind not in (ActionKind.FILL, ActionKind.PRESS_SEQUENTIALLY):
                continue
            _obs_val = (_st.default_test_value or "").strip()
            if not _obs_val:
                continue
            # Mandatory Fix 4: Module-scoped value_to_var reuse across paired fields and multi-step flows
            if _obs_val in _value_to_var:
                _existing_vn = _value_to_var[_obs_val]
                _st.input_param_name = _existing_vn
                _st.value_source = _var_source_map[_existing_vn]
                continue

            _loc_obj = _final_loc_by_prop.get(_st.target_property)
            _field_hint = " ".join([
                _st.target_property or "",
                (_loc_obj.value or "") if _loc_obj else "",
                (_loc_obj.container.has_text or "") if (_loc_obj and _loc_obj.container) else "",
            ])

            # 1. Check external_fixture (OTP / 2FA / API key / promo code)
            _ext_matched = False
            for _pat, _vbase, _env_name in _EXTERNAL_FIXTURE_PATTERNS:
                if re.search(_pat, _field_hint, re.I):
                    _vn = _alloc_var_name(_vbase)
                    runtime_vars.append(
                        RuntimeVarIR(
                            var_name=_vn,
                            source="external_fixture",
                            env_var=_env_name,
                            required=True,
                        )
                    )
                    _st.input_param_name = _vn
                    _st.value_source = ValueSourceKind.EXTERNAL_FIXTURE
                    _var_source_map[_vn] = ValueSourceKind.EXTERNAL_FIXTURE
                    if len(_obs_val) >= 4:
                        _value_to_var[_obs_val] = _vn
                    _ext_matched = True
                    break
            if _ext_matched:
                continue

            # 2. Check unique_value (strictly registration/creation context + unique identifier field, never login-only or password)
            if (
                _is_registration_ctx
                and _st.action_role != ActionRole.LOGIN_SETUP
                and not re.search(r"\b(?:pass(?:word|code)?|pwd)\b", _field_hint, re.I)
                and re.search(r"\b(?:user\s*name|email|e-?mail|handle|login\s*id|slug)\b", _field_hint, re.I)
            ):
                if re.search(r"\b(?:email|e-?mail)\b", _field_hint, re.I) or "@" in _obs_val:
                    _shape = UniqueValueShape.EMAIL
                    _vbase = "uniqueEmail"
                elif re.search(r"\bslug\b", _field_hint, re.I):
                    _shape = UniqueValueShape.SLUG
                    _vbase = "uniqueSlug"
                else:
                    _shape = UniqueValueShape.USERNAME
                    _vbase = "uniqueUsername"
                _vn = _alloc_var_name(_vbase)
                runtime_vars.append(
                    RuntimeVarIR(
                        var_name=_vn,
                        source="unique_value",
                        unique_shape=_shape,
                        prefix="qa",
                    )
                )
                _st.input_param_name = _vn
                _st.value_source = ValueSourceKind.UNIQUE_VALUE
                _var_source_map[_vn] = ValueSourceKind.UNIQUE_VALUE
                if len(_obs_val) >= 4:
                    _value_to_var[_obs_val] = _vn

    if runtime_vars:
        # Synchronize PomMethodIR.params and SpecCallIR.pom_var_args
        _method_params_map: dict[str, list[str]] = {}
        for _m in methods:
            _seen_p: list[str] = list(_m.params)
            for _st in _m.steps:
                if _st.input_param_name and _st.input_param_name not in _seen_p:
                    _seen_p.append(_st.input_param_name)
            _m.params = _seen_p
            _method_params_map[_m.method_name] = _seen_p

        # Generalize any locator in final_locators that hardcoded a one-time exploration literal
        for _tloc in final_locators:
            if _tloc.value:
                for _obs_lit, _vn in _value_to_var.items():
                    if len(_obs_lit) >= 4 and _obs_lit in _tloc.value:
                        _tpos = _tloc.value.find(_obs_lit)
                        _tpref = re.escape(_tloc.value[:_tpos])
                        _tsuff = re.escape(_tloc.value[_tpos + len(_obs_lit):])
                        _tloc.match_mode = MatchMode.REGEX
                        _tloc.value = f"^{_tpref}\\S+{_tsuff}$"
                        _tloc.regex_flags = "i"
                        _tloc.exact = None
                        break

        for _call in filtered_spec_flow:
            if _call.step_type == "pom_call" and _call.pom_method:
                _mp = _method_params_map.get(_call.pom_method, [])
                if _mp:
                    _call.pom_args = [""] * len(_mp)
                    _call.pom_var_args = list(_mp)
            elif _call.step_type == "assertion" and _call.assertion:
                _a = _call.assertion
                _ev = _a.expected_value or ""
                if _ev and not _a.expected_var_name:
                    for _obs_lit, _vn in _value_to_var.items():
                        if _ev == _obs_lit or (len(_obs_lit) >= 4 and _obs_lit in _ev):
                            _pos = _ev.find(_obs_lit)
                            _pref = _ev[:_pos]
                            _suff = _ev[_pos + len(_obs_lit):]
                            _a.expected_var_name = _vn
                            _a.expected_prefix = _pref or None
                            _a.expected_suffix = _suff or None
                            _a.expected_value = None
                            if _obs_lit in (_a.description or ""):
                                _a.description = _a.description.replace(_obs_lit, f"${{{_vn}}}")
                            if _a.checkpoint:
                                if _a.checkpoint.expected_value and _obs_lit in _a.checkpoint.expected_value:
                                    _a.checkpoint.expected_value = _a.checkpoint.expected_value.replace(_obs_lit, f"${{{_vn}}}")
                                if _obs_lit in (_a.checkpoint.expected_state or ""):
                                    _a.checkpoint.expected_state = _a.checkpoint.expected_state.replace(_obs_lit, f"${{{_vn}}}")
                            # Generalize target locator if it hardcoded the one-time exploration literal
                            if _a.target_property and _a.target_property in _final_loc_by_prop:
                                _tloc = _final_loc_by_prop[_a.target_property]
                                if _tloc.value and _obs_lit in _tloc.value:
                                    _tpos = _tloc.value.find(_obs_lit)
                                    _tpref = re.escape(_tloc.value[:_tpos])
                                    _tsuff = re.escape(_tloc.value[_tpos + len(_obs_lit):])
                                    _tloc.match_mode = MatchMode.REGEX
                                    _tloc.value = f"^{_tpref}\\S+{_tsuff}$"
                                    _tloc.regex_flags = "i"
                                    _tloc.exact = None
                            break

    resolved_ss_path = storage_state_path or (
        compact_trace.get("storage_state_path") if isinstance(compact_trace, dict) else None
    )
    resolved_setup_steps = setup_boundary_steps or (
        int(compact_trace.get("setup_boundary_steps") or 0) if isinstance(compact_trace, dict) else 0
    )
    return TestPlanIR(
        module_name=clean_module,
        pom_class_name=pom_class,
        pom_instance_name=pom_instance,
        test_title=clean_title,
        base_url_fallback=base_url,
        storage_state_path=resolved_ss_path,
        setup_boundary_steps=resolved_setup_steps,
        runtime_vars=runtime_vars,
        locators=final_locators,
        methods=methods,
        spec_flow=filtered_spec_flow,
        observed_nodes=observed_nodes_map,
        checkpoints=_all_checkpoints,
    )







def extract_frames_from_playwright_locator(loc_str: str) -> list[FrameSelectorIR]:

    """Parse nested iframe hops from observed target playwright_locator string."""

    if not loc_str or ("locator('iframe" not in loc_str and 'locator("iframe' not in loc_str and "frameLocator(" not in loc_str):

        return []

    frames: list[FrameSelectorIR] = []

    pattern = r"(?:locator\(['\"]iframe\[([^\]]+)\]['\"]\)\.contentFrame\(\)|frameLocator\(['\"](?:iframe\[([^\]]+)\]|([^'\"]+))['\"]\)(?:\.nth\((\d+)\))?)"

    for m in re.finditer(pattern, loc_str):

        attr_expr = m.group(1) or m.group(2) or m.group(3) or ""

        nth_val = m.group(4) if len(m.groups()) >= 4 else None

        nth_idx = int(nth_val) if nth_val is not None else None

        m_title = re.search(r'title=["\']([^"\']+)["\']', attr_expr)

        m_name = re.search(r'name=["\']([^"\']+)["\']', attr_expr)

        m_src = re.search(r'src\*?=["\']([^"\']+)["\']', attr_expr)

        if m_title:

            frames.append(FrameSelectorIR(title=m_title.group(1), nth_index=nth_idx))

        elif m_name:

            frames.append(FrameSelectorIR(name=m_name.group(1), nth_index=nth_idx))

        elif m_src:

            frames.append(FrameSelectorIR(url_substring=m_src.group(1), nth_index=nth_idx))

        elif attr_expr.strip() == "iframe":

            frames.append(FrameSelectorIR(selector="iframe", nth_index=nth_idx))

        elif attr_expr.strip():

            frames.append(FrameSelectorIR(selector=attr_expr.strip(), nth_index=nth_idx))

    return frames





def build_locator_chain_ir(
    property_name: str,
    target: dict,
    snapshot_records: list[tuple[str, str, str, str]],
) -> LocatorChainIR:
    loc = _build_locator_chain_ir_impl(property_name, target, snapshot_records)
    obs_role = (target.get("role") or "").strip().lower() or None
    if obs_role and not loc.observed_role and (loc.role or "").strip().lower() != obs_role:
        loc.observed_role = obs_role
    return loc


def _build_locator_chain_ir_impl(

    property_name: str,

    target: dict,

    snapshot_records: list[tuple[str, str, str, str]],

) -> LocatorChainIR:

    """

    Resolve a trace target into a strict-mode-safe LocatorChainIR:

      1. Preserve ordered nested iframe hops (frameLocator chain).

      2. Detect dynamic numeric counter badges -> MatchMode.ANCHORED_BADGE_REGEX.

      3. Check exact uniqueness across snapshot_records.

      4. Escalate to named landmark or row/listitem container scope if ambiguous or unlabeled.

      5. Fall back to trace-recorded observed_index ONLY if still ambiguous inside the same container.

    """

    role = (target.get("role") or "").strip()
    raw_name = (target.get("name") or "").strip()
    is_zero_box = not bool(target.get("is_visible", True)) or (
        target.get("box_w", 1) == 0 or target.get("box_h", 1) == 0
    )
    has_click_wrapper = bool(
        target.get("click_wrapper_ref")
        or str(target.get("click_wrapper_role") or "").strip().lower() in ("generic", "label")
    )
    is_clipped_toggle = bool(role in ("checkbox", "radio", "switch") and (is_zero_box or has_click_wrapper))

    # v1.2 Step 1: Authoritative live captured_locator fast path (verified count() === 1 at capture time)
    _cap_ver_raw = target.get("captured_locator_verified")
    _cap_ver = _cap_ver_raw is True or (isinstance(_cap_ver_raw, str) and _cap_ver_raw.strip().lower() == "true")
    _cap_cnt_raw = target.get("captured_locator_count")
    _cap_cnt = (
        _cap_cnt_raw
        if (isinstance(_cap_cnt_raw, int) and not isinstance(_cap_cnt_raw, bool))
        else (int(_cap_cnt_raw.strip()) if isinstance(_cap_cnt_raw, str) and _cap_cnt_raw.strip().isdigit() else None)
    )
    _cap_loc_str = target.get("captured_locator").strip() if isinstance(target.get("captured_locator"), str) else ""
    if (
        _cap_ver
        and _cap_cnt == 1
        and _cap_loc_str
        and not (is_clipped_toggle and _cap_loc_str.startswith("getByLabel("))
    ):
        from utils.locator_parser import parse_raw_locator_expr, parsed_to_locator_chain_ir, strip_trailing_index

        _parsed_live = parse_raw_locator_expr(_cap_loc_str)
        if _parsed_live is not None and not _parsed_live.is_naked_interactive_role:
            return parsed_to_locator_chain_ir(
                strip_trailing_index(_parsed_live),
                property_name,
                locator_source="live_captured",
                observed_role=role or None,
            )

    raw_frame_entries = target.get("frames") or target.get("frame_chain") or []
    frames: list[FrameSelectorIR] = []
    for f in raw_frame_entries:
        if isinstance(f, dict):
            frames.append(
                FrameSelectorIR(
                    title=f.get("title"),
                    name=f.get("name"),
                    url_substring=f.get("url_substring") or f.get("src"),
                    selector=f.get("selector"),
                    nth_index=f.get("nth_index") if f.get("nth_index") is not None else f.get("index"),
                )
            )
        elif isinstance(f, str) and f.strip():
            frames.append(FrameSelectorIR(selector=f.strip()))

    if not frames and target.get("frame_url"):
        frames = [FrameSelectorIR(url_substring=str(target["frame_url"]).strip())]

    if not frames and target.get("playwright_locator"):

        frames = extract_frames_from_playwright_locator(target["playwright_locator"])



    role = (target.get("role") or "").strip()

    raw_name = (target.get("name") or "").strip()

    is_zero_box = not bool(target.get("is_visible", True)) or (

        target.get("box_w", 1) == 0 or target.get("box_h", 1) == 0

    )



    # Portal-Aware Menu Container Scoping (Radix UI / Material UI portal to document.body):

    if role in ("menuitem", "menuitemcheckbox", "menuitemradio"):

        base_label, shortcut, is_pref = separate_accessible_name_and_shortcut(raw_name)

        menu_scope = ContainerScopeIR(role="menu", match_mode=MatchMode.NONE)

        if shortcut:

            regex_pat = build_bounded_shortcut_regex(base_label, is_prefix=is_pref)

            return LocatorChainIR(

                property_name=property_name,

                frames=frames,

                container=menu_scope,

                role=role,

                match_mode=MatchMode.REGEX,

                value=regex_pat,

                regex_flags="i",

                nth_index=None,  # Cardinality verified: strict-mode safe without .first() or .nth()

                is_zero_box_wrapper=is_zero_box,

            )

        else:

            return LocatorChainIR(

                property_name=property_name,

                frames=frames,

                container=menu_scope,

                role=role,

                match_mode=MatchMode.EXACT,

                value=base_label,

                nth_index=None,

                is_zero_box_wrapper=is_zero_box,

            )



    # Case A: Unlabeled control inside an identified row/listitem container (e.g. SVG icon button)

    c_dict = target.get("container") if isinstance(target.get("container"), dict) else {}

    row_anchor = (target.get("container_anchor_text") or target.get("context") or c_dict.get("anchor") or "").strip()

    container_role = (target.get("container_role") or c_dict.get("role") or ("row" if row_anchor else "")).strip()

    if not raw_name and role and container_role in ("row", "listitem", "article", "group") and row_anchor:

        return LocatorChainIR(

            property_name=property_name,

            frames=frames,

            container=ContainerScopeIR(

                role=container_role,

                match_mode=MatchMode.REGEX,

                regex_pattern=re.escape(row_anchor),

                regex_flags="i",

            ),

            role=role,

            match_mode=MatchMode.NONE,

            is_zero_box_wrapper=is_zero_box,

        )



    # Case A2: Named control inside an identified row/listitem container (e.g. table action button "Open menu")

    role_matches = [rec for rec in snapshot_records if len(rec) >= 2 and rec[0] == role and rec[1] == raw_name]

    is_ambiguous = (int(target.get("observed_count") or 1) > 1) or (len(role_matches) > 1)

    if raw_name and row_anchor and container_role in ("row", "listitem", "article", "group") and role not in ("cell", "gridcell", "generic") and is_ambiguous:

        base_label, has_badge = strip_counter_badge(raw_name, role=role, target=target)

        match_mode = MatchMode.ANCHORED_BADGE_REGEX if has_badge else MatchMode.EXACT

        context_count = 1

        try:

            context_count = int(target.get("context_count") or 1)

        except Exception:

            context_count = 1

        obs_idx = None

        if context_count > 1:

            try:

                obs_idx = int(target.get("context_index") if target.get("context_index") is not None else target.get("observed_index", 0))

            except Exception:

                obs_idx = None

        _use_text_exact = bool(is_zero_box and role in ("checkbox", "radio", "switch") and raw_name)
        return LocatorChainIR(

            property_name=property_name,

            frames=frames,

            container=ContainerScopeIR(

                role=container_role,

                match_mode=MatchMode.NONE,

                has_text=row_anchor,

            ),

            role=None if _use_text_exact else role,

            match_mode=MatchMode.TEXT_EXACT if _use_text_exact else match_mode,

            value=base_label if has_badge else raw_name,

            regex_flags="i",

            nth_index=obs_idx,

            is_zero_box_wrapper=is_zero_box,

        )



    # Case B: Non-ARIA fallback (disconnected label placeholder or exact visible text)

    # Unnamed native checkbox/radio/switch -> emit role locator with nth_index (never TEXT_EXACT / property_name)
    if role in ("checkbox", "radio", "switch") and not is_clipped_toggle and (not raw_name or raw_name.lower() == role.lower()):
        container = target.get("container") or {}
        scope = None
        if isinstance(container, dict) and container.get("role"):
            c_role = str(container["role"]).strip().lower()
            c_anchor = str(container.get("anchor") or container.get("name") or "").strip()
            if c_role in ("row", "listitem", "region", "group", "article", "dialog", "form"):
                if c_anchor:
                    scope = ContainerScopeIR(role=c_role, match_mode=MatchMode.NONE, has_text=c_anchor)
                else:
                    scope = ContainerScopeIR(role=c_role, match_mode=MatchMode.NONE)
        if scope is None:
            landmark = target.get("landmark") or {}
            if isinstance(landmark, dict) and landmark.get("role"):
                lm_name_val = (landmark.get("name") or "").strip() or None
                scope = ContainerScopeIR(
                    role=landmark["role"],
                    match_mode=MatchMode.EXACT if lm_name_val else MatchMode.NONE,
                    name=lm_name_val,
                )
        try:
            _obs_cnt = int(target.get("observed_count") or 1)
        except Exception:
            _obs_cnt = 1
        try:
            _ctx_cnt = int(target.get("context_count") or 1)
        except Exception:
            _ctx_cnt = 1
        _raw_idx = target.get("context_index") if target.get("context_index") is not None else target.get("observed_index", 0)
        try:
            _obs_idx = int(_raw_idx or 0)
        except Exception:
            _obs_idx = 0
        return LocatorChainIR(
            property_name=property_name,
            frames=frames,
            container=scope,
            role=role,
            match_mode=MatchMode.NONE,
            value=None,
            nth_index=_obs_idx if (_obs_cnt > 1 or _ctx_cnt > 1) else None,
        )

    # Unlabeled native form control -> emit bare getByRole(role) (never invent fake text)
    if not raw_name and role in ("combobox", "textbox", "spinbutton", "slider", "searchbox"):
        placeholder = (target.get("placeholder") or "").strip()
        if placeholder:
            return LocatorChainIR(
                property_name=property_name,
                frames=frames,
                match_mode=MatchMode.PLACEHOLDER_EXACT,
                value=placeholder,
                nth_index=int(target.get("observed_index") or 0) if int(target.get("observed_count") or 1) > 1 else None,
            )
        label = (target.get("label") or target.get("aria_label") or "").strip()
        if label:
            return LocatorChainIR(
                property_name=property_name,
                frames=frames,
                match_mode=MatchMode.LABEL_EXACT,
                value=label,
                nth_index=int(target.get("observed_index") or 0) if int(target.get("observed_count") or 1) > 1 else None,
            )
        # v1.1.3 Fix 3: Prefer nearest unique label-bearing container (e.g., table row with adjacent label cell)
        container = target.get("container") or {}
        scope = None
        if isinstance(container, dict) and container.get("role") and container.get("anchor"):
            c_role = str(container["role"]).strip().lower()
            c_anchor = str(container["anchor"]).strip()
            if c_role in ("row", "listitem", "region", "group", "article", "dialog") and c_anchor:
                scope = ContainerScopeIR(
                    role=c_role,
                    match_mode=MatchMode.NONE,
                    has_text=c_anchor,
                )
        if scope is None:
            landmark = target.get("landmark") or {}
            if isinstance(landmark, dict) and landmark.get("role"):
                scope = ContainerScopeIR(
                    role=landmark["role"],
                    match_mode=MatchMode.EXACT,
                    name=landmark.get("name") or None,
                )
        obs_idx_val = int(target.get("observed_index") or 0)
        obs_cnt_val = int(target.get("observed_count") or 1)
        if scope is not None:
            return LocatorChainIR(
                property_name=property_name,
                frames=frames,
                container=scope,
                role=role,
                match_mode=MatchMode.NONE,
                value=None,
                nth_index=obs_idx_val if obs_cnt_val > 1 else None,
            )
        # v1.1.4 Fix 1: Fail closed under AST Rule 13 when an unnamed control lacks a genuine narrow container.
        return LocatorChainIR(
            property_name=property_name,
            frames=frames,
            container=None,
            role=role,
            match_mode=MatchMode.NONE,
            value=None,
            nth_index=obs_idx_val if obs_cnt_val > 1 else None,
        )

    if not role or role in ("generic", "text") or (not raw_name and not target.get("placeholder") and not target.get("dom_text")):

        placeholder = (target.get("placeholder") or "").strip()

        if placeholder:

            return LocatorChainIR(

                property_name=property_name,

                frames=frames,

                match_mode=MatchMode.PLACEHOLDER_EXACT,

                value=placeholder,

                nth_index=target.get("observed_index") if target.get("observed_count", 1) > 1 else None,

            )

        dom_text = (target.get("dom_text") or raw_name).strip()

        if not dom_text:

            # Check label or fallback

            dom_text = (target.get("label") or target.get("aria_label") or property_name).strip()

        landmark = target.get("landmark") or {}

        scope = None

        if isinstance(landmark, dict) and landmark.get("role"):

            scope = ContainerScopeIR(

                role=landmark["role"],

                match_mode=MatchMode.EXACT,

                name=landmark.get("name") or None,

            )

        return LocatorChainIR(

            property_name=property_name,

            frames=frames,

            container=scope,

            match_mode=MatchMode.TEXT_EXACT,

            value=dom_text,

            nth_index=target.get("observed_index") if target.get("observed_count", 1) > 1 else None,

        )



    # If role is present but raw_name is empty, check placeholder or label

    if not raw_name:

        placeholder = (target.get("placeholder") or "").strip()

        if placeholder:

            return LocatorChainIR(

                property_name=property_name,

                frames=frames,

                match_mode=MatchMode.PLACEHOLDER_EXACT,

                value=placeholder,

                nth_index=target.get("observed_index") if target.get("observed_count", 1) > 1 else None,

            )

        label = (target.get("label") or target.get("aria_label") or "").strip()

        if label:

            return LocatorChainIR(

                property_name=property_name,

                frames=frames,

                match_mode=MatchMode.LABEL_EXACT,

                value=label,

                nth_index=target.get("observed_index") if target.get("observed_count", 1) > 1 else None,

            )



    # Case C: Named ARIA role target — check counter badge + exact/landmark uniqueness

    if role in ("cell", "gridcell") and raw_name:
        clean_name = re.sub(r'[\xa0\s]+', ' ', raw_name).strip()
        subj = clean_name.split(' - ')[0].strip() if ' - ' in clean_name else clean_name
        grid_scope = _resolve_gridcell_container(target, snapshot_records) if role == "gridcell" else None
        return LocatorChainIR(
            property_name=property_name,
            frames=frames,
            container=grid_scope,
            role=role,
            match_mode=MatchMode.REGEX,
            value=re.escape(subj),
            regex_flags="i",
            is_zero_box_wrapper=is_zero_box,
        )

    base_label, has_badge = strip_counter_badge(raw_name, role=role, target=target)

    match_mode = MatchMode.ANCHORED_BADGE_REGEX if has_badge else MatchMode.EXACT



    def matches_record(rec_role: str, rec_name: str) -> bool:

        if rec_role != role:

            return False

        if has_badge:

            rec_base, _ = strip_counter_badge(rec_name, role=rec_role, target=target)

            return rec_base.casefold() == base_label.casefold()

        return rec_name == raw_name



    exact_matches = [rec for rec in snapshot_records if matches_record(rec[0], rec[1])]



    landmark = target.get("landmark") or {}

    lm_role = (landmark.get("role") or "").strip() if isinstance(landmark, dict) else ""

    lm_name = (landmark.get("name") or "").strip() if isinstance(landmark, dict) else ""



    scope: Optional[ContainerScopeIR] = None

    if lm_role and (lm_name or lm_role == "main"):

        # Top-level page landmarks like 'main' do not exist inside child iframe documents

        if not (frames and lm_role == "main"):

            scope = ContainerScopeIR(

                role=lm_role,

                match_mode=MatchMode.NONE if lm_role == "main" else MatchMode.EXACT,

                name=None if lm_role == "main" else (lm_name or None),

            )



    # Whenever a target possesses a named landmark, ALWAYS scope it inside ContainerScopeIR.

    # This ensures stability across page transitions and re-renders (e.g. GitHub repo navbar vs sidebar).

    if scope is not None:

        in_scope_count = sum(

            1 for rec in exact_matches

            if len(rec) >= 4 and rec[2] == lm_role and rec[3] == lm_name

        )

        nth_idx = (target.get("context_index") if target.get("context_index") is not None else target.get("observed_index")) if in_scope_count > 1 else None
        _scope_wrapper_val = (str(target.get("click_wrapper_name") or "") or (base_label if has_badge else raw_name) or raw_name).strip()
        _scope_use_text_exact = bool(is_clipped_toggle and _scope_wrapper_val)

        return LocatorChainIR(

            property_name=property_name,

            frames=frames,

            container=scope,

            role=None if _scope_use_text_exact else role,

            match_mode=MatchMode.TEXT_EXACT if _scope_use_text_exact else match_mode,

            value=_scope_wrapper_val if _scope_use_text_exact else (base_label if has_badge else raw_name),

            regex_flags="i",

            nth_index=None if _scope_use_text_exact else nth_idx,

            is_zero_box_wrapper=is_zero_box,

        )



    # No landmark available:

    observed_count = 1

    try:

        observed_count = int(target.get("observed_count") or 1)

    except Exception:

        observed_count = 1



    # 1. Unique across snapshot -> emit exact: true with no container
    _use_text_exact = bool(is_clipped_toggle and (target.get("click_wrapper_name") or raw_name))
    _c_role = None if _use_text_exact else role
    _c_match_mode = MatchMode.TEXT_EXACT if _use_text_exact else match_mode
    _c_regex_flags = "i"
    _c_value = (
        (str(target.get("click_wrapper_name") or "") or (base_label if has_badge else raw_name) or raw_name).strip()
        if _use_text_exact
        else (base_label if has_badge else raw_name)
    )

    if len(exact_matches) <= 1 and observed_count <= 1:

        return LocatorChainIR(

            property_name=property_name,

            frames=frames,

            role=_c_role,

            match_mode=_c_match_mode,

            value=_c_value,

            regex_flags=_c_regex_flags,

            is_zero_box_wrapper=is_zero_box,

        )



    # 2. Ambiguous and no landmark -> prefer parent container anchor scope (.filter({ hasText })) over brittle nth()
    c_dict = target.get("container") if isinstance(target.get("container"), dict) else {}
    c_role = (target.get("container_role") or c_dict.get("role") or "").strip()
    c_anchor = (target.get("container_anchor_text") or c_dict.get("anchor") or c_dict.get("name") or "").strip()
    if c_role in ("listitem", "row", "article", "region", "group", "dialog", "form", "table", "grid") and c_anchor:
        return LocatorChainIR(
            property_name=property_name,
            frames=frames,
            container=ContainerScopeIR(role=c_role, match_mode=MatchMode.NONE, has_text=c_anchor),
            role=_c_role,
            match_mode=_c_match_mode,
            value=_c_value,
            regex_flags=_c_regex_flags,
            is_zero_box_wrapper=is_zero_box,
        )

    # 3. Fallback to trace-recorded occurrence index (never blind .first())

    obs_idx = 0

    try:

        obs_idx = int(target.get("observed_index", 0))

    except Exception:

        obs_idx = 0

    return LocatorChainIR(

        property_name=property_name,

        frames=frames,

        role=_c_role,

        match_mode=_c_match_mode,

        value=_c_value,

        regex_flags=_c_regex_flags,

        nth_index=obs_idx,

        is_zero_box_wrapper=is_zero_box,

    )



def emit_test_plan_to_files(plan: TestPlanIR, pom_path: str, spec_path: str) -> None:

    import json

    import subprocess

    import tempfile

    from pathlib import Path



    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as tf:

        tf.write(plan.model_dump_json(indent=2))

        temp_ir = tf.name



    try:

        res = subprocess.run(

            ['node', 'validators/ts_emitter.js', temp_ir, str(pom_path), str(spec_path)],

            capture_output=True,

            text=True,

            check=False,

        )

        if res.returncode != 0:

            raise RuntimeError(f'ts_emitter failed (code {res.returncode}):\n{res.stderr}\n{res.stdout}')

    finally:

        try:

            Path(temp_ir).unlink(missing_ok=True)

        except Exception:

            pass



