"""Clean-room Python port of the 3 core browser intelligence modules:
1. Snapshot Engine (compact_tree, RoleNameTracker, hint_targets, CURSOR_DETECTION_JS)
2. Structural Snapshot Diffing (SnapshotDiffResult, diff_snapshots)
3. Durable Ref & Role Registry (RefEntry, RefMap, normalize_ax_role)
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Optional


# ── 1. Role Taxonomy & Snapshot Engine (snapshot.rs) ─────────────────────────

INTERACTIVE_ROLES: frozenset[str] = frozenset({
    "button",
    "link",
    "textbox",
    "checkbox",
    "radio",
    "combobox",
    "listbox",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "option",
    "searchbox",
    "slider",
    "spinbutton",
    "switch",
    "tab",
    "treeitem",
    "DisclosureTriangle",
    "ColorWell",
    "Iframe",
})

TABLE_CELL_ROLES: frozenset[str] = frozenset({
    "cell",
    "gridcell",
    "columnheader",
    "rowheader",
})

CONTENT_ROLES: frozenset[str] = frozenset({
    "heading",
    "listitem",
    "article",
    "region",
    "main",
    "navigation",
})

STRUCTURAL_ROLES: frozenset[str] = frozenset({
    "generic",
    "group",
    "list",
    "table",
    "row",
    "rowgroup",
    "grid",
    "treegrid",
    "menu",
    "menubar",
    "toolbar",
    "tablist",
    "tree",
    "directory",
    "document",
    "application",
    "presentation",
    "none",
    "WebArea",
    "RootWebArea",
})


def normalize_ax_role(role: str) -> str:
    """Normalize Chromium/Playwright AX role strings to canonical lowercase ARIA roles."""
    if not isinstance(role, str):
        return ""
    r = role.strip()
    aliases = {
        "RootWebArea": "document",
        "WebArea": "document",
        "StaticText": "text",
        "InlineTextBox": "text",
        "LineBreak": "text",
        "DisclosureTriangle": "button",
    }
    return aliases.get(r, r.lower())


class RoleNameTracker:
    """Track per-context (role, name) occurrences and assign deterministic nth indices."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.entries: list[tuple[int, str]] = []

    def track(self, role: str, name: str, node_idx: int) -> int:
        key = f"{role}:{name}"
        nth = self.counts.get(key, 0)
        self.counts[key] = nth + 1
        self.entries.append((node_idx, key))
        return nth

    def get_duplicates(self) -> dict[str, int]:
        return {k: v for k, v in self.counts.items() if v > 1}


def compact_tree(tree: str, interactive: bool = True) -> str:
    """Linear-time O(N) AX tree compactor.

    Retains interactive/named content lines and their direct ancestor chain,
    pruning empty structural wrapper nodes.
    """
    if not isinstance(tree, str) or not tree.strip():
        return ""
    lines = tree.splitlines()
    if not lines:
        return ""

    keep = [False] * len(lines)
    ancestors: list[tuple[int, int]] = []

    for i, line in enumerate(lines):
        stripped = line.lstrip(" ")
        indent = (len(line) - len(stripped)) // 2
        while ancestors and ancestors[-1][1] >= indent:
            ancestors.pop()

        if "[ref=" in line or ": " in line or (not interactive and ' "' in line):
            keep[i] = True
            for anc_idx, _ in ancestors:
                keep[anc_idx] = True

        ancestors.append((i, indent))

    output = "\n".join(line for i, line in enumerate(lines) if keep[i])
    if not output.strip() and interactive:
        return "(no interactive elements)"
    return output


def hint_targets(nodes: list[dict]) -> list[int]:
    """Return indices of interactive controls whose (role, label) is empty or shared (>1)."""
    label_counts: dict[tuple[str, str], int] = {}
    for node in nodes:
        if not node.get("ref"):
            continue
        role = str(node.get("role") or "")
        label = str(node.get("name") or "").strip()
        label_counts[(role, label)] = label_counts.get((role, label), 0) + 1

    flagged: list[int] = []
    for idx, node in enumerate(nodes):
        if not node.get("ref"):
            continue
        role = str(node.get("role") or "")
        is_control = bool(node.get("cursor_info")) or (role in INTERACTIVE_ROLES and role != "Iframe")
        if not is_control:
            continue
        label = str(node.get("name") or "").strip()
        if label == "" or label_counts.get((role, label), 0) > 1:
            flagged.append(idx)
    return flagged


HINT_FUNCTION_JS: str = r"""
(el) => {
    const tail = (s, sep) => (s || '').split(sep).pop();
    const use = el.querySelector('svg use');
    const svg = el.querySelector('svg[id], svg[data-icon]');
    const mark = el.querySelector('svg[class], i[class]');
    const img = el.querySelector('img[src]:not([src^="data:"])');
    const icon = use ? tail(use.getAttribute('href') || use.getAttribute('xlink:href'), '#')
        : svg ? (svg.id || svg.dataset.icon)
        : mark ? (mark.getAttribute('class') || '').split(/\s+/).filter((c) => /^(lucide|fa|bi|mdi|ri|ti|icon)-/.test(c)).join(' ')
        : '';
    const file = img ? tail((img.getAttribute('src') || '').split(/[?#]/)[0], '/').replace(/\.\w+$/, '') : '';
    const key = ['data-testid', 'name', 'id'].find((k) => /^(?!.*\d{3})[a-z][\w-]*$/i.test(el.getAttribute(k) || ''));
    const row = el.closest('tr, li, article, [role="row"], [role="listitem"], [class*="card"], [class*="product"]');
    const near = row ? (row.innerText || '').replace(el.innerText || '', '').replace(/\s+/g, ' ').trim() : '';
    return [icon && ('icon:' + icon), file && ('img:' + file), key && (key + ':' + el.getAttribute(key)), near && ('in:' + near)]
        .filter(Boolean).map((s) => s.slice(0, 48)).join('; ');
}
"""


CURSOR_DETECTION_JS: str = r"""
(root) => {
    const results = [];
    const scope = root || document.body;
    if (!scope) return results;

    const interactiveRoles = {
        button: 1, link: 1, textbox: 1, checkbox: 1, radio: 1, combobox: 1, listbox: 1,
        menuitem: 1, menuitemcheckbox: 1, menuitemradio: 1, option: 1, searchbox: 1,
        slider: 1, spinbutton: 1, switch: 1, tab: 1, treeitem: 1
    };
    const interactiveTags = {
        a: 1, button: 1, input: 1, select: 1, textarea: 1, details: 1, summary: 1
    };

    const allElements = scope.querySelectorAll('*');
    for (let i = 0; i < allElements.length; i++) {
        const el = allElements[i];
        if (el.closest && el.closest('[hidden], [aria-hidden="true"]')) continue;

        const tagName = el.tagName.toLowerCase();
        if (interactiveTags[tagName]) continue;

        const role = el.getAttribute('role');
        if (role && interactiveRoles[role.toLowerCase()]) continue;

        const computedStyle = getComputedStyle(el);
        const hasCursorPointer = computedStyle.cursor === 'pointer';
        const hasOnClick = el.hasAttribute('onclick') || el.onclick !== null;
        const tabIndex = el.getAttribute('tabindex');
        const hasTabIndex = tabIndex !== null && tabIndex !== '-1';
        const ce = el.getAttribute('contenteditable');
        const isEditable = ce === '' || ce === 'true';

        if (!hasCursorPointer && !hasOnClick && !hasTabIndex && !isEditable) continue;

        // Skip elements that only inherit cursor:pointer from an ancestor
        if (hasCursorPointer && !hasOnClick && !hasTabIndex && !isEditable) {
            const parent = el.parentElement;
            if (parent && getComputedStyle(parent).cursor === 'pointer') continue;
        }

        const text = (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 100);
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) continue;

        let hiddenInputType = null;
        let hiddenInputChecked = null;
        const hiddenInput = el.querySelector('input[type="radio"], input[type="checkbox"]');
        if (hiddenInput) {
            const hiddenStyle = getComputedStyle(hiddenInput);
            if (hiddenStyle.display === 'none' || hiddenStyle.visibility === 'hidden' || hiddenInput.hidden) {
                hiddenInputType = hiddenInput.type;
                hiddenInputChecked = hiddenInput.indeterminate ? 'mixed' : String(hiddenInput.checked);
            }
        }

        const idx = results.length;
        el.setAttribute('data-qa-cursor-id', String(idx));
        results.push({
            cursorId: idx,
            text,
            tagName,
            hasOnClick,
            hasCursorPointer,
            hasTabIndex,
            isEditable,
            hiddenInputType,
            hiddenInputChecked
        });
        if (results.length >= 60) break;
    }
    return results;
}
"""


# ── 2. Structural Snapshot Diffing (diff.rs) ─────────────────────────────────

@dataclass
class SnapshotDiffResult:
    diff: str
    additions: int
    removals: int
    unchanged: int
    changed: bool


def diff_snapshots(before: str, after: str) -> SnapshotDiffResult:
    """Compute a structural line diff between two AX snapshots (diff.rs::diff_snapshots)."""
    if before == after:
        unchanged = len(before.splitlines()) if before else 0
        return SnapshotDiffResult(
            diff="",
            additions=0,
            removals=0,
            unchanged=unchanged,
            changed=False,
        )

    before_lines = before.splitlines()
    after_lines = after.splitlines()
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines)

    additions = 0
    removals = 0
    unchanged = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            unchanged += i2 - i1
        elif tag == "insert":
            additions += j2 - j1
        elif tag == "delete":
            removals += i2 - i1
        elif tag == "replace":
            removals += i2 - i1
            additions += j2 - j1

    diff_text = "\n".join(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile="before",
            tofile="after",
            lineterm="",
            n=3,
        )
    )
    changed = additions > 0 or removals > 0
    return SnapshotDiffResult(
        diff=diff_text,
        additions=additions,
        removals=removals,
        unchanged=unchanged,
        changed=changed,
    )


# ── 3. Durable Ref & Role Registry (element.rs) ──────────────────────────────

@dataclass
class RefEntry:
    role: str
    name: str
    backend_node_id: Optional[int] = None
    nth: Optional[int] = None
    selector: Optional[str] = None
    frame_id: Optional[str] = None
    allow_role_fallback: bool = True
    document: Optional[tuple[str, str]] = None


@dataclass
class DocumentRefs:
    session: str
    loader: str
    refs: dict[int, str] = field(default_factory=dict)


class RefMap:
    """Durable ref registry with document/session invalidation across SPA updates."""

    def __init__(self) -> None:
        self.map: dict[str, RefEntry] = {}
        self.documents: dict[tuple[str, Optional[str]], DocumentRefs] = {}
        self.next_ref: int = 1

    def allocate_ref(self) -> str:
        ref_id = f"e{self.next_ref}"
        self.next_ref += 1
        return ref_id

    def add(
        self,
        ref_id: str,
        backend_node_id: Optional[int],
        role: str,
        name: str,
        nth: Optional[int] = None,
    ) -> None:
        self.add_with_frame(ref_id, backend_node_id, role, name, nth, None)

    def add_with_frame(
        self,
        ref_id: str,
        backend_node_id: Optional[int],
        role: str,
        name: str,
        nth: Optional[int] = None,
        frame_id: Optional[str] = None,
        document: Optional[tuple[str, str]] = None,
    ) -> None:
        self.map[ref_id] = RefEntry(
            backend_node_id=backend_node_id,
            role=role,
            name=name,
            nth=nth,
            selector=None,
            frame_id=frame_id,
            allow_role_fallback=True,
            document=document,
        )

    def add_exact_backend_node(self, ref_id: str, backend_node_id: int) -> None:
        self.map[ref_id] = RefEntry(
            backend_node_id=backend_node_id,
            role="",
            name="",
            nth=None,
            selector=None,
            frame_id=None,
            allow_role_fallback=False,
            document=None,
        )

    def begin_document(self, session: str, frame_id: Optional[str], loader: Optional[str]) -> bool:
        """Return True if the same document/session is active (refs stay valid); False if replaced."""
        key = (session, frame_id)
        existing = self.documents.get(key)
        if existing and loader and existing.loader == loader and existing.session == session:
            return True
        if loader:
            self.documents[key] = DocumentRefs(session=session, loader=loader)
        else:
            self.documents.pop(key, None)
        # Invalidate stale refs belonging to the replaced document/frame
        stale = [
            rid for rid, entry in self.map.items()
            if entry.frame_id == frame_id and entry.document != (session, loader or "")
        ]
        for rid in stale:
            del self.map[rid]
        return False

    def get(self, ref_id: str) -> Optional[RefEntry]:
        return self.map.get(ref_id)


def drop_natively_interactive(cursor_elements: dict[int, dict], tree_nodes: list[dict]) -> dict[int, dict]:
    """Drop native cursor-interactive entries already represented as interactive AX nodes (snapshot.rs::drop_natively_interactive)."""
    interactive_bids = {
        node["backend_node_id"]
        for node in tree_nodes
        if node.get("backend_node_id") is not None
        and node.get("role") in INTERACTIVE_ROLES
        and node.get("role") != "Iframe"
    }
    return {
        bid: info
        for bid, info in cursor_elements.items()
        if not (info.get("native") and bid in interactive_bids)
    }


def promote_hidden_inputs(tree_nodes: list[dict], cursor_elements: dict[int, dict]) -> list[dict]:
    """Promote <label>/generic nodes wrapping hidden radio/checkbox inputs (snapshot.rs::promote_hidden_inputs)."""
    promoted = [dict(node) for node in tree_nodes]
    for node in promoted:
        if node.get("role") not in ("LabelText", "generic", "label"):
            continue
        bid = node.get("backend_node_id")
        if bid is None or bid not in cursor_elements:
            continue
        cursor_info = cursor_elements[bid]
        hidden_kind = cursor_info.get("hiddenInputType")
        if hidden_kind in ("radio", "checkbox"):
            node["role"] = hidden_kind
            if not (node.get("name") or "").strip() and cursor_info.get("text"):
                node["name"] = cursor_info["text"]
            if cursor_info.get("hiddenInputChecked") is not None:
                node["checked"] = cursor_info["hiddenInputChecked"]
    return promoted


LABEL_OBSTRUCTION_CHECK_JS: str = r"""
(el, hit) => {
    if (!el || !hit) return false;
    for (let n = el; n; n = n.parentElement) {
        if (n === hit) return true;
    }
    const hitLabel = hit.closest ? hit.closest('label') : null;
    if (hitLabel && (hitLabel.control === el || hitLabel.contains(el))) return true;
    const elLabel = el.closest ? el.closest('label') : null;
    if (elLabel && elLabel.contains(hit)) return true;
    return false;
}
"""


IFRAME_CONTROLS_JS: str = r"""
() => {
    const results = [];
    const walkFrames = (doc, parentChain, depth) => {
        if (!doc || depth > 3 || results.length >= 40) return;
        const frames = doc.querySelectorAll('iframe, frame');
        for (let fIdx = 0; fIdx < frames.length; fIdx++) {
            const frameEl = frames[fIdx];
            const rect = frameEl.getBoundingClientRect();
            if (rect.width === 0 || rect.height === 0) continue;
            let childDoc = null;
            try { childDoc = frameEl.contentDocument; } catch (e) { continue; }
            if (!childDoc || !childDoc.body) continue;
            const frameTitle = (frameEl.getAttribute('title') || '').trim();
            const frameName = (frameEl.getAttribute('name') || '').trim();
            const frameSrc = (frameEl.getAttribute('src') || '').trim();
            const currentFrameInfo = {
                index: fIdx,
                title: frameTitle,
                name: frameName,
                src: frameSrc
            };
            const currentChain = parentChain.concat([currentFrameInfo]);
            const controls = childDoc.querySelectorAll('button, a, input, select, textarea, [role="button"], [role="link"], [role="textbox"]');
            for (const el of controls) {
                const r = el.getBoundingClientRect();
                const st = childDoc.defaultView.getComputedStyle(el);
                if (r.width === 0 || r.height === 0 || st.visibility === 'hidden' || st.display === 'none') continue;
                const name = (el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('placeholder') || el.innerText || el.value || '').trim().replace(/\s+/g, ' ').slice(0, 100);
                if (!name) continue;
                const cid = results.length;
                el.setAttribute('data-qa-iframe-id', String(cid));
                const tag = el.tagName.toLowerCase();
                const role = el.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'input' ? (el.type === 'search' ? 'searchbox' : el.type === 'checkbox' ? 'checkbox' : el.type === 'radio' ? 'radio' : 'textbox') : tag === 'select' ? 'combobox' : tag === 'textarea' ? 'textbox' : 'button');
                results.push({
                    iframeId: cid,
                    frameChain: currentChain,
                    frameIndex: fIdx,
                    frameTitle,
                    frameName,
                    frameSrc,
                    role,
                    name
                });
                if (results.length >= 40) return;
            }
            walkFrames(childDoc, currentChain, depth + 1);
        }
    };
    walkFrames(document, [], 0);
    return results;
}
"""


SHADOW_DOM_CONTROLS_JS: str = r"""
() => {
    const getShadowRoot = (el) => {
        try {
            if (el instanceof HTMLElement && globalThis.chrome && globalThis.chrome.dom && globalThis.chrome.dom.openOrClosedShadowRoot) {
                const r = globalThis.chrome.dom.openOrClosedShadowRoot(el);
                if (r) return r;
            }
        } catch {}
        try { return el.shadowRoot || null; } catch { return null; }
    };
    const results = [];
    const walkShadow = (root, depth) => {
        if (!root || depth > 4 || results.length >= 40) return;
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
        while (walker.nextNode()) {
            const el = walker.currentNode;
            const sr = getShadowRoot(el);
            if (sr) {
                const controls = sr.querySelectorAll('button, a, input, select, textarea, [role="button"], [role="link"], [role="textbox"]');
                for (const c of controls) {
                    const r = c.getBoundingClientRect();
                    const st = getComputedStyle(c);
                    if (r.width === 0 || r.height === 0 || st.visibility === 'hidden' || st.display === 'none') continue;
                    const name = (c.getAttribute('aria-label') || c.getAttribute('title') || c.getAttribute('placeholder') || c.innerText || c.value || '').trim().replace(/\s+/g, ' ').slice(0, 100);
                    if (!name) continue;
                    const sid = results.length;
                    c.setAttribute('data-qa-shadow-id', String(sid));
                    const tag = c.tagName.toLowerCase();
                    const role = c.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'input' ? 'textbox' : 'button');
                    results.push({ shadowId: sid, role, name });
                    if (results.length >= 40) return;
                }
                walkShadow(sr, depth + 1);
            }
        }
    };
    walkShadow(document, 0);
    return results;
}
"""


CANVAS_DETECT_JS: str = r"""
() => {
    const canvases = Array.from(document.querySelectorAll('canvas'));
    return canvases.filter(c => {
        const r = c.getBoundingClientRect();
        const st = getComputedStyle(c);
        return r.width >= 100 && r.height >= 100 && st.display !== 'none' && st.visibility !== 'hidden';
    }).length;
}
"""
