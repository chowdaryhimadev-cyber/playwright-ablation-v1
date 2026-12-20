"""Clean-room Stage-1 (Explore + Trace) hygiene helpers.

Provides:
- PUA icon-font glyph stripping for clean accessible names
- Landing HTTP / browser-error fast-fail detection (never false-positives on login walls)
- O(N) compact AX-tree pruning with dense list/table sibling capping
- Landmark + non-landmark sibling block segmentation & topmost visible modal isolation JS
- Custom ARIA popover/dropdown selection JS covering option/menuitem/menuitemcheckbox/menuitemradio/checkbox/button
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional, Sequence

_PUA_CHAR_RE = re.compile(r"[\ue000-\uf8ff]+")
_ESCAPED_PUA_RE = re.compile(r"(?:\\u|(?<![a-zA-Z0-9])u)[eEfF][0-9a-fA-F]{3}(?=\s|$)")
_HTTP_STATUS_RE = re.compile(r"^\s*-\s*HTTP status:\s*(\d{3})\b", re.I | re.M)
_PAGE_TITLE_RE = re.compile(r"^\s*-\s*Page Title:\s*(.+?)\s*$", re.I | re.M)
_REF_RE = re.compile(r"\[ref=([^\]]+)\]")
_ROLE_LINE_RE = re.compile(r"^\s*-\s*([a-zA-Z0-9_-]+)\b")

_DENSE_CONTAINER_ROLES = frozenset({"list", "table", "grid", "rowgroup", "tree", "listbox", "menu"})
_SIBLING_ITEM_ROLES = frozenset({"listitem", "row", "treeitem", "option", "menuitem", "menuitemcheckbox", "menuitemradio", "article"})
_IMPORTANT_LINE_TOKENS = (
    "[active]",
    "[focused]",
    "[selected]",
    "[checked]",
    "[expanded]",
    "alertdialog",
    "- dialog",
    "- alert",
    "- status",
)


def strip_pua_icons(text: str) -> str:
    """Remove Private-Use-Area icon glyphs (and stray escaped PUA tokens) without altering real labels."""
    if not text:
        return ""
    cleaned = _PUA_CHAR_RE.sub(" ", str(text))
    cleaned = _ESCAPED_PUA_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_http_status(snapshot: str) -> Optional[int]:
    """Parse `- HTTP status: <NNN>` from an MCP snapshot header if present."""
    if not snapshot:
        return None
    m = _HTTP_STATUS_RE.search(snapshot[:2000])
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def extract_page_title(snapshot: str) -> str:
    """Parse `- Page Title: ...` from an MCP snapshot header if present."""
    if not snapshot:
        return ""
    m = _PAGE_TITLE_RE.search(snapshot[:2000])
    return m.group(1).strip() if m else ""


def is_fatal_landing_error(
    url: str,
    http_status: Optional[int],
    title: str = "",
    controls: Sequence[Mapping[str, Any]] | None = None,
) -> Optional[str]:
    """Return a structured INFRA_ERROR code when initial navigation hits a dead/rate-limited page.

    Strictly avoids false positives on normal 200/302/401/403 login walls.
    """
    low_url = (url or "").strip().lower()
    if low_url.startswith(("chrome-error://", "about:neterror", "edge-error://")):
        return "BROWSER_ERROR_PAGE"

    if http_status is not None:
        if http_status >= 500:
            return f"HTTP_{http_status}_ON_LANDING"
        if http_status == 429:
            return "HTTP_429_RATE_LIMITED"

    # Title-only fallback only when there are zero interactive controls (never trips on a real login form)
    if not controls and title:
        low_title = title.strip().lower()
        if re.search(r"\b(?:502 bad gateway|503 service unavailable|504 gateway time-?out|526:\s*invalid ssl|error 5\d\d)\b", low_title):
            return "HTTP_5XX_ERROR_PAGE"
        if re.search(r"\b(?:429 too many requests|rate limit exceeded)\b", low_title):
            return "HTTP_429_RATE_LIMITED"
    return None


def _leading_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _prune_empty_branches(tree_lines: list[str], *, keep_text: bool = True) -> list[str]:
    """O(N) single-pass ancestor-stack pruning that drops empty structural wrapper lines."""
    if not tree_lines:
        return []
    keep = [False] * len(tree_lines)
    ancestors: list[tuple[int, int]] = []  # (line_idx, indent)

    for idx, raw in enumerate(tree_lines):
        stripped = raw.strip()
        if not stripped:
            continue
        indent = _leading_indent(raw)
        while ancestors and ancestors[-1][1] >= indent:
            ancestors.pop()

        is_valuable = (
            "[ref=" in raw
            or ": " in stripped
            or (keep_text and ' "' in raw)
            or any(tok in raw for tok in _IMPORTANT_LINE_TOKENS)
        )
        if is_valuable:
            keep[idx] = True
            for anc_idx, _ in ancestors:
                keep[anc_idx] = True

        ancestors.append((idx, indent))

    return [line for idx, line in enumerate(tree_lines) if keep[idx]]


def _cap_dense_siblings(
    tree_lines: list[str],
    *,
    max_siblings: int = 8,
    preserve_refs: set[str] | None = None,
) -> list[str]:
    """Cap repetitive sibling items inside dense list/table/grid containers while preserving important items."""
    if not tree_lines or max_siblings <= 0:
        return tree_lines

    pres = preserve_refs or set()
    n = len(tree_lines)
    indents = [_leading_indent(ln) for ln in tree_lines]
    roles: list[str] = []
    for ln in tree_lines:
        m = _ROLE_LINE_RE.match(ln)
        roles.append(m.group(1).lower() if m else "")

    # Precompute subtree end index (exclusive) for every line via monotonic stack
    subtree_end = [n] * n
    stack: list[int] = []
    for i in range(n):
        while stack and indents[stack[-1]] >= indents[i]:
            subtree_end[stack.pop()] = i
        stack.append(i)

    def _subtree_is_protected(start: int, end: int) -> bool:
        for k in range(start, end):
            ln = tree_lines[k]
            if any(tok in ln for tok in _IMPORTANT_LINE_TOKENS):
                return True
            if pres:
                m_ref = _REF_RE.search(ln)
                if m_ref and m_ref.group(1).strip() in pres:
                    return True
        return False

    drop = [False] * n
    summaries: dict[int, tuple[int, int]] = {}  # line_idx -> (indent, omitted_count)

    # Track direct sibling item counts per active dense container
    for i in range(n):
        if drop[i] or roles[i] not in _DENSE_CONTAINER_ROLES:
            continue
        c_end = subtree_end[i]
        # Collect direct child item blocks (first indentation level below container with a sibling-item role)
        item_blocks: list[tuple[int, int, int]] = []  # (start, end, indent)
        j = i + 1
        while j < c_end:
            if roles[j] in _SIBLING_ITEM_ROLES:
                b_end = subtree_end[j]
                item_blocks.append((j, b_end, indents[j]))
                j = b_end
            else:
                j += 1

        if len(item_blocks) <= max_siblings:
            continue

        kept_non_protected = 0
        omitted = 0
        last_kept_end = item_blocks[0][1]
        item_indent = item_blocks[0][2]
        for b_start, b_end, b_ind in item_blocks:
            if _subtree_is_protected(b_start, b_end):
                last_kept_end = b_end
                continue
            if kept_non_protected < max_siblings:
                kept_non_protected += 1
                last_kept_end = b_end
            else:
                omitted += 1
                for k in range(b_start, b_end):
                    drop[k] = True

        if omitted > 0:
            prev_ind, prev_cnt = summaries.get(last_kept_end, (item_indent, 0))
            summaries[last_kept_end] = (prev_ind, prev_cnt + omitted)

    out: list[str] = []
    for i in range(n):
        if i in summaries:
            s_ind, s_cnt = summaries[i]
            out.append(f'{" " * s_ind}- text: "... (+{s_cnt} more sibling items compacted)"')
        if not drop[i]:
            out.append(tree_lines[i])
    if n in summaries:
        s_ind, s_cnt = summaries[n]
        out.append(f'{" " * s_ind}- text: "... (+{s_cnt} more sibling items compacted)"')
    return out


def compact_ax_lines(
    snapshot: str,
    *,
    keep_text: bool = True,
    max_siblings_per_container: int = 8,
    max_chars: int = 16000,
    preserve_refs: set[str] | None = None,
) -> str:
    """Compact an MCP accessibility snapshot by pruning empty branches and capping dense sibling lists."""
    if not snapshot:
        return ""

    raw_lines = snapshot.splitlines()
    header_lines: list[str] = []
    tree_lines: list[str] = []
    footer_lines: list[str] = []

    # Separate optional `### Page` / ```yaml fences from the indented AX tree
    in_fence = False
    seen_fence = False
    for ln in raw_lines:
        stripped = ln.strip()
        if not seen_fence and stripped.startswith("```"):
            seen_fence = True
            in_fence = True
            header_lines.append(ln)
            continue
        if in_fence and stripped == "```":
            in_fence = False
            footer_lines.append(ln)
            continue
        if seen_fence:
            if in_fence:
                tree_lines.append(ln)
            else:
                footer_lines.append(ln)
        elif stripped.startswith("###") or stripped.startswith("- Page ") or stripped.startswith("- HTTP ") or stripped.startswith("- Console:"):
            header_lines.append(ln)
        else:
            tree_lines.append(ln)

    pruned = _prune_empty_branches(tree_lines, keep_text=keep_text)

    cap = max_siblings_per_container
    compacted_tree = _cap_dense_siblings(pruned, max_siblings=cap, preserve_refs=preserve_refs)
    assembled = "\n".join(header_lines + compacted_tree + footer_lines)

    while len(assembled) > max_chars and cap > 2:
        cap = max(2, cap // 2)
        compacted_tree = _cap_dense_siblings(pruned, max_siblings=cap, preserve_refs=preserve_refs)
        assembled = "\n".join(header_lines + compacted_tree + footer_lines)

    if len(assembled) > max_chars:
        keep_head = max(400, int(max_chars * 0.65))
        keep_tail = max(200, max_chars - keep_head - 64)
        assembled = (
            assembled[:keep_head]
            + "\n... [ax snapshot compacted for synthesis budget] ...\n"
            + assembled[-keep_tail:]
        )
    return assembled


def build_region_aware_rendered_js() -> str:
    """Return JS capturing rendered text, semantic landmarks, non-landmark sibling blocks, and topmost modal isolation."""
    return r"""() => {
  const isVis = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const cs = window.getComputedStyle(el);
    if (!cs) return false;
    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') return false;
    if (parseFloat(cs.opacity || '1') <= 0.01) return false;
    const r = el.getBoundingClientRect();
    if (!r || r.width < 2 || r.height < 2) return false;
    if (r.right < 0 || r.bottom < 0 || r.left > (window.innerWidth || 1280) + 4000) return false;
    return true;
  };

  // 1. Topmost visible aria-modal dialog isolation
  const modalCandidates = Array.from(
    document.querySelectorAll('[role="dialog"][aria-modal="true"], [role="alertdialog"][aria-modal="true"], dialog[open]')
  ).filter((el) => isVis(el));

  let topmostModal = null;
  if (modalCandidates.length === 1) {
    topmostModal = modalCandidates[0];
  } else if (modalCandidates.length > 1) {
    let bestScore = -1e9;
    for (let i = 0; i < modalCandidates.length; i++) {
      const m = modalCandidates[i];
      const z = parseInt(window.getComputedStyle(m).zIndex || '0', 10);
      const score = (Number.isFinite(z) ? z * 1000 : 0) + i;
      if (score >= bestScore) {
        bestScore = score;
        topmostModal = m;
      }
    }
  }

  const linesOf = (el, cap) => {
    if (!el) return [];
    const raw = (el.innerText || '').trim();
    if (!raw) return [];
    const out = [];
    const seen = new Set();
    for (const part of raw.split(/\r?\n/)) {
      const s = part.replace(/[\uE000-\uF8FF]+/g, ' ').replace(/\s+/g, ' ').trim();
      if (!s || seen.has(s)) continue;
      seen.add(s);
      out.push(s.slice(0, 180));
      if (out.length >= cap) break;
    }
    return out;
  };

  const regions = {
    dialog: [],
    main: [],
    complementary: [],
    navigation: [],
    banner: [],
    contentinfo: [],
    other: [],
  };

  if (topmostModal) {
    const mLines = linesOf(topmostModal, 80);
    regions.dialog = mLines;
    return {
      url: location.href,
      active_modal: true,
      text: ((topmostModal.innerText || '').trim()).slice(0, 12000),
      regions,
      blocks: [{ id: 'dialog_0', landmark: 'dialog', lines: mLines }],
    };
  }

  const landmarkSpecs = [
    ['main', 'main, [role="main"]'],
    ['complementary', 'aside, [role="complementary"]'],
    ['navigation', 'nav, [role="navigation"]'],
    ['banner', 'header, [role="banner"]'],
    ['contentinfo', 'footer, [role="contentinfo"]'],
    ['dialog', '[role="dialog"], [role="alertdialog"], dialog[open]'],
  ];

  const claimed = new Set();
  for (const [key, sel] of landmarkSpecs) {
    const els = Array.from(document.querySelectorAll(sel)).filter((el) => isVis(el));
    const bucket = [];
    const seen = new Set();
    for (const el of els) {
      claimed.add(el);
      for (const ln of linesOf(el, 40)) {
        if (!seen.has(ln)) {
          seen.add(ln);
          bucket.push(ln);
          if (bucket.length >= 60) break;
        }
      }
      if (bucket.length >= 60) break;
    }
    regions[key] = bucket;
  }

  // 2. Non-landmark structural sibling blocks (for Bootstrap / div-only layouts without <main>/<aside>)
  const blocks = [];
  const body = document.body;
  if (body) {
    const findLayoutColumns = (root) => {
      const visChildren = Array.from(root.children || []).filter((ch) => {
        const tag = (ch.tagName || '').toLowerCase();
        if (tag === 'script' || tag === 'style' || tag === 'noscript' || tag === 'header' || tag === 'footer' || tag === 'nav') return false;
        return isVis(ch);
      });
      if (visChildren.length === 1 && visChildren[0].children && visChildren[0].children.length > 0) {
        return findLayoutColumns(visChildren[0]);
      }
      // Look one level deeper if a single row wrapper holds side-by-side columns
      const expanded = [];
      for (const ch of visChildren) {
        const sub = Array.from(ch.children || []).filter((s) => isVis(s));
        if (sub.length >= 2 && sub.length <= 6) {
          const lefts = new Set(sub.map((s) => Math.round(s.getBoundingClientRect().left / 40)));
          if (lefts.size >= 2) {
            expanded.push(...sub);
            continue;
          }
        }
        expanded.push(ch);
      }
      return expanded;
    };

    const cols = findLayoutColumns(body).slice(0, 8);
    for (let i = 0; i < cols.length; i++) {
      const col = cols[i];
      const tag = (col.tagName || '').toLowerCase();
      const role = (col.getAttribute('role') || '').toLowerCase();
      let lm = 'other';
      if (tag === 'main' || role === 'main') lm = 'main';
      else if (tag === 'aside' || role === 'complementary') lm = 'complementary';
      else if (tag === 'nav' || role === 'navigation') lm = 'navigation';
      const bLines = linesOf(col, 40);
      if (bLines.length > 0) {
        blocks.push({ id: 'block_' + i, landmark: lm, lines: bLines });
      }
    }
  }

  const allText = (document.body && document.body.innerText ? document.body.innerText : '').trim().slice(0, 12000);
  if (!regions.main.length && blocks.length) {
    const otherLines = [];
    const seen = new Set();
    for (const b of blocks) {
      for (const ln of b.lines) {
        if (!seen.has(ln)) {
          seen.add(ln);
          otherLines.push(ln);
          if (otherLines.length >= 60) break;
        }
      }
      if (otherLines.length >= 60) break;
    }
    regions.other = otherLines;
  }

  return {
    url: location.href,
    active_modal: false,
    text: allText,
    regions,
    blocks,
  };
}"""


def build_custom_popover_select_js(target_name: str, option_value: str) -> str:
    """Return JS to open a custom ARIA dropdown/popover and click a matching option across common ARIA roles."""
    template = r"""() => {
  const targetName = __TARGET_NAME__;
  const optionVal = __OPTION_VALUE__;
  const norm = (s) => String(s || '').replace(/[\uE000-\uF8FF]+/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
  const tName = norm(targetName);
  const tOpt = norm(optionVal);

  const isVis = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const cs = window.getComputedStyle(el);
    if (!cs || cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.01) return false;
    const r = el.getBoundingClientRect();
    return Boolean(r && r.width > 1 && r.height > 1);
  };

  const labelFor = (el) => {
    const aria = el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('title'));
    if (aria) return norm(aria);
    return norm(el.innerText || el.textContent || el.value || '');
  };

  const ITEM_SELECTOR = '[role="option"], [role="menuitem"], [role="menuitemcheckbox"], [role="menuitemradio"], [role="checkbox"], [role="button"], button, input[type="checkbox"]';
  const OVERLAY_SELECTOR = '[role="listbox"], [role="menu"], [role="dialog"], [role="alertdialog"], [aria-modal="true"]';

  const findOptionIn = (scope) => {
    const items = Array.from(scope.querySelectorAll(ITEM_SELECTOR)).filter((el) => isVis(el));
    const exact = items.find((el) => {
      const lbl = labelFor(el);
      const dv = norm(el.getAttribute && el.getAttribute('data-value'));
      return (tOpt && (lbl === tOpt || dv === tOpt));
    });
    if (exact) return { hit: exact, items };
    const partial = items.find((el) => tOpt && labelFor(el).includes(tOpt));
    return { hit: partial || null, items };
  };

  // 1. Check already-open overlays first
  const openOverlays = Array.from(document.querySelectorAll(OVERLAY_SELECTOR)).filter((el) => isVis(el));
  for (let i = openOverlays.length - 1; i >= 0; i--) {
    const { hit } = findOptionIn(openOverlays[i]);
    if (hit) {
      hit.click();
      return { ok: true, method: 'custom_aria_popover_open', value: (hit.innerText || hit.textContent || optionVal).trim() };
    }
  }

  // 2. Locate and click the trigger to open its overlay
  const triggers = Array.from(
    document.querySelectorAll('[role="combobox"], [aria-haspopup], [aria-expanded], button, summary')
  ).filter((el) => isVis(el) && (el.tagName || '').toLowerCase() !== 'select');

  const trigger =
    triggers.find((el) => tName && labelFor(el) === tName)
    || triggers.find((el) => tName && labelFor(el).includes(tName))
    || triggers.find((el) => el.getAttribute('aria-haspopup') || el.getAttribute('role') === 'combobox');

  if (!trigger) {
    return { ok: false, reason: 'popover_trigger_not_found', available_options: [] };
  }

  const ctrlIds = ((trigger.getAttribute('aria-controls') || '') + ' ' + (trigger.getAttribute('aria-owns') || '')).trim();
  const expandedBefore = trigger.getAttribute('aria-expanded');
  if (expandedBefore !== 'true') {
    trigger.focus();
    trigger.click();
  }

  let overlay = null;
  if (ctrlIds) {
    for (const id of ctrlIds.split(/\s+/)) {
      const candidate = document.getElementById(id);
      if (candidate && isVis(candidate)) {
        overlay = candidate;
        break;
      }
    }
  }
  if (!overlay) {
    const afterOverlays = Array.from(document.querySelectorAll(OVERLAY_SELECTOR)).filter((el) => isVis(el));
    if (afterOverlays.length) overlay = afterOverlays[afterOverlays.length - 1];
  }

  if (!overlay) {
    return { ok: false, reason: 'popover_overlay_not_mounted', opened: true, available_options: [] };
  }

  const { hit, items } = findOptionIn(overlay);
  if (hit) {
    hit.click();
    return { ok: true, method: 'custom_aria_popover', value: (hit.innerText || hit.textContent || optionVal).trim() };
  }

  return {
    ok: false,
    reason: 'popover_option_not_found',
    opened: true,
    available_options: items.slice(0, 12).map((el) => (el.getAttribute('aria-label') || el.innerText || el.textContent || '').trim()).filter(Boolean),
  };
}"""
    return (
        template.replace("__TARGET_NAME__", json.dumps((target_name or "").strip()))
        .replace("__OPTION_VALUE__", json.dumps((option_value or "").strip()))
    )
