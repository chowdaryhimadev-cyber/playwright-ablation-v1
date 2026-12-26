"""Deterministic text-first browser X-Ray observer (hit-tested DOM, states/icons, network/console settle, mutation diff)."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

ScreenZone = Literal["modal", "header", "sidebar", "footer", "main"]
NameSource = Literal["aria", "text", "label", "placeholder", "svg_title", "tooltip", "icon_class", "attr", "none"]
_ARIA_ACCESSIBLE_NAME_SOURCES: frozenset[str] = frozenset({"aria", "text", "label", "svg_title"})
_INTERACTIVE_PRIORITY_ROLES: frozenset[str] = frozenset(
    {"textbox", "searchbox", "combobox", "listbox", "checkbox", "radio", "switch", "button", "menuitem", "tab"}
)

_STATIC_ASSET_EXTENSIONS: tuple[str, ...] = (
    ".css",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".woff",
    ".woff2",
    ".ttf",
    ".ico",
    ".map",
)

_STATIC_RESOURCE_TYPES: frozenset[str] = frozenset({"stylesheet", "image", "font", "media"})
_READ_ONLY_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
_ZONE_DISPLAY_ORDER: tuple[ScreenZone, ...] = ("modal", "header", "sidebar", "main", "footer")


@dataclass(frozen=True)
class XRayElement:
    """Single visible, hit-tested element extracted from the live viewport."""

    node_id: str
    role: str
    name: str
    tag: str
    zone: ScreenZone
    bbox: tuple[int, int, int, int]
    states: dict[str, Any] = field(default_factory=dict)
    stable_key: str = ""
    locator_hint: str = ""
    dom_path: str = ""
    name_source: NameSource = "text"
    css_fallback: str = ""
    test_id: str = ""
    test_id_attr: str = ""
    tooltip_attr: str = ""
    tooltip_val: str = ""
    offscreen: Literal["above", "below"] | None = None
    container_role: str = ""
    container_text: str = ""


@dataclass(frozen=True)
class XRaySnapshot:
    """Point-in-time visible viewport snapshot with excluded occluded/hidden element counts."""

    url: str
    title: str
    viewport: tuple[int, int]
    elements: list[XRayElement] = field(default_factory=list)
    excluded_hidden_count: int = 0
    excluded_occluded_count: int = 0
    offscreen_count: int = 0
    scroll_y: int = 0
    scroll_height: int = 0
    viewport_height: int = 720
    aria_snapshot: str = ""

    @property
    def excluded_total(self) -> int:
        return self.excluded_hidden_count + self.excluded_occluded_count


@dataclass(frozen=True)
class NetworkResponseEvent:
    """Tracked non-static HTTP response recorded during an action step."""

    method: str
    path: str
    status: int
    ok: bool
    duration_ms: int
    url: str = ""


@dataclass(frozen=True)
class NetworkFailureEvent:
    """Tracked non-static network request failure recorded during an action step."""

    method: str
    path: str
    error_text: str
    url: str = ""


@dataclass(frozen=True)
class StepTelemetry:
    """Network responses, failed requests, and console/page errors drained after an action."""

    responses: list[NetworkResponseEvent] = field(default_factory=list)
    failed_requests: list[NetworkFailureEvent] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)

    @property
    def has_non_get_response(self) -> bool:
        return any(r.method.upper() not in _READ_ONLY_HTTP_METHODS for r in self.responses) or any(
            f.method.upper() not in _READ_ONLY_HTTP_METHODS for f in self.failed_requests
        )

    @property
    def has_errors(self) -> bool:
        return bool(
            self.failed_requests
            or self.console_errors
            or self.page_errors
            or any(r.status >= 400 for r in self.responses)
        )


@dataclass(frozen=True)
class ElementMutation:
    """Compact before/after record for an element whose label or interactive states changed."""

    node_id: str
    role: str
    zone: ScreenZone
    before_name: str
    after_name: str
    changes: dict[str, tuple[Any, Any]]


@dataclass(frozen=True)
class XRayDiff:
    """Structured mutation delta between pre-action and post-action XRaySnapshots."""

    url_changed: tuple[str, str] | None
    title_changed: tuple[str, str] | None
    added: list[XRayElement] = field(default_factory=list)
    removed: list[XRayElement] = field(default_factory=list)
    changed: list[ElementMutation] = field(default_factory=list)
    non_get_api_fired: bool = False
    has_meaningful_delta: bool = False


_XRAY_CAPTURE_JS = r"""
() => {
  const CANDIDATE_SELECTOR = [
    'a', 'button', 'input', 'select', 'textarea',
    '[role="button"]', '[role="link"]', '[role="textbox"]', '[role="combobox"]',
    '[role="menuitem"]', '[role="tab"]', '[role="checkbox"]', '[role="radio"]',
    '[role="switch"]', '[role="alert"]', '[role="status"]', '[aria-live]',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', '[role="heading"]'
  ].join(', ');

  const TABLE_CELL_SELECTOR = 'td, th, [role="cell"], [role="gridcell"], [role="columnheader"]';
  const INTERACTIVE_ANCESTOR_SELECTOR = 'a, button, input, select, textarea, [role="button"], [role="link"], [role="menuitem"], [role="tab"]';

  const ICON_PREFIX_RE = /^(?:icons?|lucide|fa[srblt]?|bi|mdi|ri|ti|ph|octicons?|heroicons?|glyphicons?)[-_](.+)$/i;
  const ICON_NOISE_TOKENS = new Set([
    'fill', 'filled', 'outline', 'outlined', 'solid', 'regular', 'light', 'thin',
    'duotone', 'sharp', 'sm', 'md', 'lg', 'xl', 'xs', 'fw', 'spin', 'pulse',
    '1x', '2x', '3x', '4x', 'icon', 'btn'
  ]);

  const vw = Math.max(1, window.innerWidth || document.documentElement.clientWidth || 1280);
  const vh = Math.max(1, window.innerHeight || document.documentElement.clientHeight || 720);

  function cleanText(raw) {
    return (raw || '').replace(/\s+/g, ' ').trim();
  }

  function isNativeCheckable(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.tagName.toLowerCase() !== 'input') return false;
    const t = (el.getAttribute('type') || '').toLowerCase();
    return t === 'checkbox' || t === 'radio';
  }

  function isHiddenInAncestry(el) {
    const checkable = isNativeCheckable(el);
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const tag = cur.tagName.toLowerCase();
      if (cur.hidden) return true;
      if (cur.hasAttribute('inert')) return true;
      if (cur.getAttribute('aria-hidden') === 'true') return true;
      if (tag === 'dialog' && !cur.hasAttribute('open')) return true;
      if (tag === 'details' && !cur.hasAttribute('open') && cur !== el) {
        const summary = cur.querySelector(':scope > summary');
        if (!summary || !summary.contains(el)) return true;
      }
      const st = window.getComputedStyle(cur);
      if (st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse') {
        return true;
      }
      if (parseFloat(st.opacity) === 0 && !(cur === el && checkable)) return true;
      cur = cur.parentElement;
    }
    return false;
  }

  function isHitAccepted(hit, el) {
    if (!hit) return false;
    if (hit === el || el.contains(hit)) return true;
    if (hit !== document.body && hit !== document.documentElement && hit.contains(el)) {
      const elStyle = window.getComputedStyle(el);
      if (elStyle.pointerEvents !== 'none') return true;
    }
    // Custom-styled opacity:0 checkbox/radio covered by its associated label or sibling visual wrapper
    if (isNativeCheckable(el) && !(hasOpenModal && !el.closest(MODAL_SELECTOR))) {
      const hitTag = hit.tagName ? hit.tagName.toLowerCase() : '';
      if (hitTag === 'label' && el.id && hit.getAttribute('for') === el.id) return true;
      if (el.parentElement && (hit === el.parentElement || el.parentElement.contains(hit))) return true;
    }
    return false;
  }

  const MODAL_SELECTOR = 'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]';
  const hasOpenModal = Array.from(document.querySelectorAll(MODAL_SELECTOR)).some(m => {
    if (isHiddenInAncestry(m)) return false;
    const mr = m.getBoundingClientRect();
    return mr.width >= 2 && mr.height >= 2;
  });

  function classifyVisibility(el, rect) {
    const ix0 = Math.max(0, rect.left);
    const iy0 = Math.max(0, rect.top);
    const ix1 = Math.min(vw, rect.right);
    const iy1 = Math.min(vh, rect.bottom);
    const iw = ix1 - ix0;
    const ih = iy1 - iy0;

    if (iw >= 2 && ih >= 2) {
      const samplePoints = [
        [ix0 + iw * 0.5, iy0 + ih * 0.5],
        [ix0 + iw * 0.25, iy0 + ih * 0.25],
        [ix0 + iw * 0.75, iy0 + ih * 0.25],
        [ix0 + iw * 0.25, iy0 + ih * 0.75],
        [ix0 + iw * 0.75, iy0 + ih * 0.75],
      ];
      for (const [px, py] of samplePoints) {
        const clampedX = Math.min(vw - 1, Math.max(0, px));
        const clampedY = Math.min(vh - 1, Math.max(0, py));
        const hit = document.elementFromPoint(clampedX, clampedY);
        if (isHitAccepted(hit, el)) {
          return { status: 'visible', offscreen: null };
        }
      }
      return { status: 'occluded', offscreen: null };
    }

    // Outside current viewport: separate true horizontal sr-only/hidden vs below/above the fold
    if (rect.right <= 0 || rect.left >= vw) {
      return { status: 'hidden', offscreen: null };
    }
    if (hasOpenModal && !el.closest(MODAL_SELECTOR)) {
      return { status: 'occluded', offscreen: null };
    }
    const cy = rect.top + rect.height * 0.5;
    return { status: 'offscreen', offscreen: cy < 0 ? 'above' : 'below' };
  }

  function resolveZone(el) {
    if (el.closest('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]')) {
      return 'modal';
    }
    if (el.closest('header, [role="banner"]')) return 'header';
    if (el.closest('aside, [role="complementary"]')) return 'sidebar';
    if (el.closest('footer, [role="contentinfo"]')) return 'footer';
    const navEl = el.closest('nav, [role="navigation"]');
    if (navEl) {
      const nr = navEl.getBoundingClientRect();
      if (nr.height > nr.width * 1.1 && nr.left <= vw * 0.25 && nr.right <= vw * 0.45) {
        return 'sidebar';
      }
      if (nr.top <= 160) {
        return 'header';
      }
    }
    return 'main';
  }

  function resolveRole(el) {
    const explicit = cleanText(el.getAttribute('role')).split(/\s+/)[0].toLowerCase();
    if (explicit) return explicit;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return el.hasAttribute('href') ? 'link' : 'generic';
    if (tag === 'button') return 'button';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'select') {
      return (el.multiple || (el.size && el.size > 1)) ? 'listbox' : 'combobox';
    }
    if (tag === 'h1' || tag === 'h2' || tag === 'h3' || tag === 'h4' || tag === 'h5' || tag === 'h6') return 'heading';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'button' || t === 'submit' || t === 'reset') return 'button';
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'search') return 'searchbox';
      if (t === 'number') return 'spinbutton';
      if (t === 'range') return 'slider';
      return 'textbox';
    }
    const live = cleanText(el.getAttribute('aria-live')).toLowerCase();
    if (live === 'assertive') return 'alert';
    if (live) return 'status';
    return tag;
  }

  function visibleTextExcludingSvg(root) {
    const parts = [];
    function walk(node) {
      if (!node) return;
      if (node.nodeType === 3) {
        const t = node.nodeValue;
        if (t) parts.push(t);
        return;
      }
      if (node.nodeType !== 1) return;
      const tag = node.tagName.toLowerCase();
      if (tag === 'svg' || tag === 'script' || tag === 'style' || tag === 'noscript') return;
      if (node.hidden || node.getAttribute('aria-hidden') === 'true') return;
      const st = window.getComputedStyle(node);
      if (st.display === 'none' || st.visibility === 'hidden') return;
      for (const child of node.childNodes) walk(child);
    }
    walk(root);
    return cleanText(parts.join(' '));
  }

  function extractIconClassToken(el) {
    const nodes = [el, ...el.querySelectorAll('svg, i, span')];
    for (const node of nodes) {
      const clsAttr = typeof node.className === 'string'
        ? node.className
        : (node.getAttribute && node.getAttribute('class')) || '';
      if (!clsAttr) continue;
      for (const rawTok of clsAttr.split(/\s+/)) {
        const m = rawTok.match(ICON_PREFIX_RE);
        if (!m) continue;
        const subTokens = m[1]
          .split(/[-_]+/)
          .map(s => s.toLowerCase())
          .filter(s => s && !ICON_NOISE_TOKENS.has(s) && !/^\d+$/.test(s));
        if (subTokens.length > 0) {
          return { label: subTokens.join(' '), rawClass: rawTok, onSelf: node === el };
        }
      }
    }
    return { label: '', rawClass: '', onSelf: false };
  }

  function extractAssociatedLabel(el) {
    if (el.labels && el.labels.length > 0) {
      const txt = Array.from(el.labels).map(l => visibleTextExcludingSvg(l)).filter(Boolean).join(' ');
      if (txt) return txt;
    }
    const id = el.getAttribute('id');
    if (id) {
      try {
        const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
        if (lbl) {
          const txt = visibleTextExcludingSvg(lbl);
          if (txt) return txt;
        }
      } catch (_) {}
    }
    return '';
  }

  function resolveNameAndSource(el, role) {
    const tag = el.tagName.toLowerCase();
    const ariaLabel = cleanText(el.getAttribute('aria-label'));
    if (ariaLabel) return { name: ariaLabel, source: 'aria', iconClass: '', tooltipAttr: '', tooltipVal: '' };

    const labelledBy = cleanText(el.getAttribute('aria-labelledby'));
    if (labelledBy) {
      const joined = labelledBy
        .split(/\s+/)
        .map(id => document.getElementById(id))
        .filter(Boolean)
        .map(n => cleanText(n.textContent))
        .filter(Boolean)
        .join(' ');
      if (joined) return { name: joined, source: 'aria', iconClass: '', tooltipAttr: '', tooltipVal: '' };
    }

    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      const assoc = extractAssociatedLabel(el);
      if (assoc) return { name: assoc, source: 'label', iconClass: '', tooltipAttr: '', tooltipVal: '' };
      const itype = (el.getAttribute('type') || 'text').toLowerCase();
      if ((itype === 'submit' || itype === 'button' || itype === 'reset') && cleanText(el.value)) {
        return { name: cleanText(el.value), source: 'text', iconClass: '', tooltipAttr: '', tooltipVal: '' };
      }
    } else {
      const visText = visibleTextExcludingSvg(el);
      if (visText) return { name: visText.slice(0, 140), source: 'text', iconClass: '', tooltipAttr: '', tooltipVal: '' };
    }

    const titleAttr = cleanText(el.getAttribute('title'));
    if (titleAttr) return { name: titleAttr, source: 'tooltip', iconClass: '', tooltipAttr: 'title', tooltipVal: titleAttr };

    const dataTooltip = cleanText(el.getAttribute('data-tooltip'));
    if (dataTooltip) return { name: dataTooltip, source: 'tooltip', iconClass: '', tooltipAttr: 'data-tooltip', tooltipVal: dataTooltip };

    const origTitle = cleanText(el.getAttribute('data-original-title'));
    if (origTitle) return { name: origTitle, source: 'tooltip', iconClass: '', tooltipAttr: 'data-original-title', tooltipVal: origTitle };

    const svgTitleNode = el.querySelector('svg title');
    if (svgTitleNode && cleanText(svgTitleNode.textContent)) {
      return { name: cleanText(svgTitleNode.textContent), source: 'svg_title', iconClass: '', tooltipAttr: '', tooltipVal: '' };
    }
    const svgAria = el.querySelector('svg[aria-label]');
    if (svgAria && cleanText(svgAria.getAttribute('aria-label'))) {
      return { name: cleanText(svgAria.getAttribute('aria-label')), source: 'svg_title', iconClass: '', tooltipAttr: '', tooltipVal: '' };
    }

    const imgAlt = el.querySelector('img[alt]');
    if (imgAlt && cleanText(imgAlt.getAttribute('alt'))) {
      return { name: cleanText(imgAlt.getAttribute('alt')), source: 'aria', iconClass: '', tooltipAttr: '', tooltipVal: '' };
    }

    const iconInfo = extractIconClassToken(el);
    if (iconInfo.label) {
      return {
        name: iconInfo.label,
        source: 'icon_class',
        iconClass: iconInfo.rawClass,
        iconOnSelf: iconInfo.onSelf,
        tooltipAttr: '',
        tooltipVal: '',
      };
    }

    if (tag === 'input' || tag === 'textarea') {
      const ph = cleanText(el.getAttribute('placeholder'));
      if (ph) return { name: ph, source: 'placeholder', iconClass: '', tooltipAttr: '', tooltipVal: '' };
    }

    const nameAttr = cleanText(el.getAttribute('name'));
    if (nameAttr) return { name: nameAttr, source: 'attr', iconClass: '', tooltipAttr: '', tooltipVal: '' };

    if (tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'password') {
      return { name: 'password', source: 'attr', iconClass: '', tooltipAttr: '', tooltipVal: '' };
    }

    return { name: '', source: 'none', iconClass: '', tooltipAttr: '', tooltipVal: '' };
  }

  function extractStates(el, role) {
    const tag = el.tagName.toLowerCase();
    const itype = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    const states = {};

    if (el.hasAttribute('aria-expanded')) {
      states.expanded = el.getAttribute('aria-expanded') === 'true';
    }
    if (el.hasAttribute('aria-haspopup')) {
      const hp = cleanText(el.getAttribute('aria-haspopup')).toLowerCase();
      if (hp && hp !== 'false') {
        states.haspopup = hp === 'true' ? true : hp;
      }
    }
    const isDisabled = Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true';
    if (isDisabled) states.disabled = true;

    const isReadonly = Boolean(el.readOnly) || el.getAttribute('aria-readonly') === 'true';
    if (isReadonly) states.readonly = true;

    if (role === 'checkbox' || role === 'radio' || role === 'switch' || el.hasAttribute('aria-checked')) {
      if (el.indeterminate || el.getAttribute('aria-checked') === 'mixed') {
        states.checked = 'mixed';
      } else if (typeof el.checked === 'boolean' && (tag === 'input')) {
        states.checked = Boolean(el.checked);
      } else {
        states.checked = el.getAttribute('aria-checked') === 'true';
      }
    }

    if (el.hasAttribute('aria-selected')) {
      states.selected = el.getAttribute('aria-selected') === 'true';
    }

    if (Boolean(el.required) || el.getAttribute('aria-required') === 'true') {
      states.required = true;
    }

    const ariaInvalid = cleanText(el.getAttribute('aria-invalid')).toLowerCase();
    if (ariaInvalid && ariaInvalid !== 'false') {
      states.invalid = true;
    }

    const nonTextInputs = new Set(['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image', 'hidden']);
    const isEditableControl =
      (!isDisabled && !isReadonly) &&
      (tag === 'textarea' ||
       tag === 'select' ||
       (tag === 'input' && !nonTextInputs.has(itype)) ||
       el.isContentEditable);
    if (isEditableControl) {
      states.editable = true;
    }

    if (tag === 'input' && !nonTextInputs.has(itype)) {
      const rawVal = el.value || '';
      if (itype === 'password') {
        states.current_value = rawVal.length > 0 ? '[REDACTED]' : '';
      } else {
        states.current_value = rawVal.slice(0, 120);
      }
    } else if (tag === 'textarea') {
      const rawVal = el.value || '';
      states.current_value = rawVal.slice(0, 120);
    } else if (tag === 'select') {
      const idx = el.selectedIndex;
      const opt = idx >= 0 && el.options ? el.options[idx] : null;
      const val = cleanText(opt ? (opt.text || opt.value) : el.value);
      states.current_value = val ? val.slice(0, 120) : '';
      if (el.options && el.options.length > 0) {
        const optList = [];
        let totalVisibleOpts = 0;
        for (const o of Array.from(el.options)) {
          if (o.hidden || (o.disabled && !o.selected)) continue;
          const oStyle = window.getComputedStyle(o);
          if (oStyle && oStyle.display === 'none') continue;
          const lbl = cleanText(o.text || o.label || '');
          const oval = cleanText(o.value || '');
          if (!lbl && !oval) continue;
          totalVisibleOpts += 1;
          if (optList.length < 25) {
            optList.push((lbl || oval).slice(0, 80));
          }
        }
        if (totalVisibleOpts > 25) {
          optList.push(`... (+${totalVisibleOpts - 25} more)`);
        }
        if (optList.length > 0) {
          states.options = optList;
        }
      }
    } else if (isEditableControl && (role === 'textbox' || role === 'searchbox' || role === 'spinbutton' || role === 'combobox')) {
      states.current_value = cleanText(el.textContent).slice(0, 120);
    }

    return states;
  }

  function computeDomPath(el) {
    const segs = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      const tag = cur.tagName.toLowerCase();
      if (cur === document.body) {
        segs.push('body');
        break;
      }
      let idx = 1;
      let sib = cur.previousElementSibling;
      while (sib) {
        if (sib.tagName === cur.tagName) idx += 1;
        sib = sib.previousElementSibling;
      }
      segs.push(`${tag}:${idx}`);
      cur = cur.parentElement;
    }
    return segs.reverse().join('>');
  }

  function computeUniqueCssFallback(el, tag, iconClass, iconOnSelf, tooltipAttr, tooltipVal, domPath) {
    const testAttrs = ['data-testid', 'data-test', 'data-cy', 'data-qa'];
    for (const ta of testAttrs) {
      const tv = cleanText(el.getAttribute(ta));
      if (tv) {
        const sel = `[${ta}=${JSON.stringify(tv)}]`;
        try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
      }
    }
    const elId = cleanText(el.getAttribute('id'));
    if (elId && !/\d{5,}/.test(elId)) {
      const sel = `#${CSS.escape(elId)}`;
      try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
    }
    if (tooltipAttr && tooltipVal) {
      const sel = `${tag}[${tooltipAttr}=${JSON.stringify(tooltipVal)}]`;
      try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
    }
    if (iconClass) {
      const sel = iconOnSelf
        ? `${tag}.${CSS.escape(iconClass)}`
        : `${tag}:has(.${CSS.escape(iconClass)})`;
      try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
    }
    const nameAttr = cleanText(el.getAttribute('name'));
    if (nameAttr) {
      const sel = `${tag}[name=${JSON.stringify(nameAttr)}]`;
      try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
    }
    if (domPath) {
      const cssFromPath = domPath
        .split('>')
        .map(seg => {
          if (seg === 'body') return 'body';
          const parts = seg.split(':');
          return parts.length === 2 ? `${parts[0]}:nth-of-type(${parts[1]})` : seg;
        })
        .join(' > ');
      try { if (document.querySelectorAll(cssFromPath).length === 1) return cssFromPath; } catch (_) {}
    }
    return '';
  }

  function extractInlineCheckableLabel(el) {
    if (!isNativeCheckable(el)) return '';
    let sib = el.nextSibling;
    while (sib) {
      if (sib.nodeType === 3) {
        const t = cleanText(sib.nodeValue);
        if (t) return t.slice(0, 80);
      } else if (sib.nodeType === 1) {
        const stag = sib.tagName.toLowerCase();
        if (stag === 'input' || stag === 'br' || stag === 'select' || stag === 'textarea' || stag === 'button') break;
        const t = visibleTextExcludingSvg(sib);
        if (t) return t.slice(0, 80);
      }
      sib = sib.nextSibling;
    }
    let prev = el.previousSibling;
    while (prev) {
      if (prev.nodeType === 3) {
        const t = cleanText(prev.nodeValue);
        if (t) return t.slice(0, 80);
      } else if (prev.nodeType === 1) {
        break;
      }
      prev = prev.previousSibling;
    }
    return cleanText(el.getAttribute('value')).slice(0, 80);
  }

  function extractContainerScope(el) {
    const scopeEl = el.closest(
      'li, [role="listitem"], tr, [role="row"], article, [role="article"], fieldset, [role="group"], section[aria-label], [role="region"], dialog[open], [role="dialog"]'
    );
    if (!scopeEl || scopeEl === el) return { containerRole: '', containerText: '' };
    const tag = scopeEl.tagName.toLowerCase();
    const explicit = cleanText(scopeEl.getAttribute('role')).split(/\s+/)[0].toLowerCase();
    let containerRole = '';
    if (tag === 'li' || explicit === 'listitem') containerRole = 'listitem';
    else if (tag === 'tr' || explicit === 'row') containerRole = 'row';
    else if (tag === 'article' || explicit === 'article') containerRole = 'article';
    else if (tag === 'fieldset' || explicit === 'group') containerRole = 'group';
    else if (tag === 'dialog' || explicit === 'dialog') containerRole = 'dialog';
    else if (tag === 'section' || explicit === 'region') containerRole = 'region';
    if (!containerRole) return { containerRole: '', containerText: '' };

    let containerText = '';
    if (containerRole === 'row') {
      const cells = Array.from(scopeEl.querySelectorAll('td, th, [role="cell"], [role="gridcell"]'));
      for (const c of cells) {
        const ct = visibleTextExcludingSvg(c);
        if (ct && ct.length >= 2 && !/^\$?\d+(?:[.,]\d+)?$/.test(ct)) {
          containerText = ct.slice(0, 80);
          break;
        }
      }
    } else if (containerRole === 'article' || containerRole === 'region' || containerRole === 'dialog') {
      const heading = scopeEl.querySelector('h1, h2, h3, h4, h5, h6, [role="heading"]');
      if (heading) {
        containerText = visibleTextExcludingSvg(heading).slice(0, 80);
      }
    }
    if (!containerText) {
      containerText = visibleTextExcludingSvg(scopeEl).slice(0, 80);
    }
    return { containerRole, containerText };
  }

  function buildLocatorHintAndBaseKey(el, role, name, source, zone, cssFallback, tooltipAttr, tooltipVal) {
    const testIdVal = cleanText(el.getAttribute('data-testid'));
    if (testIdVal) {
      return {
        locatorHint: `testid=${JSON.stringify(testIdVal)}`,
        baseKey: `${zone}|testid:${testIdVal}`,
        testId: testIdVal,
        testIdAttr: 'data-testid',
      };
    }
    let secondaryTestId = '';
    let secondaryTestAttr = '';
    for (const ta of ['data-test', 'data-cy', 'data-qa']) {
      const tv = cleanText(el.getAttribute(ta));
      if (tv) {
        secondaryTestId = tv;
        secondaryTestAttr = ta;
        break;
      }
    }
    const elId = cleanText(el.getAttribute('id'));
    const stableId = elId && !/\d{5,}/.test(elId) ? elId : '';
    if (source === 'label' && name) {
      return {
        locatorHint: `label=${JSON.stringify(name)}`,
        baseKey: `${zone}|label:${role}:${name}`,
        testId: secondaryTestId,
        testIdAttr: secondaryTestAttr,
      };
    }
    if (source === 'placeholder' && name) {
      return {
        locatorHint: `placeholder=${JSON.stringify(name)}`,
        baseKey: `${zone}|placeholder:${role}:${name}`,
        testId: secondaryTestId,
        testIdAttr: secondaryTestAttr,
      };
    }
    if (source === 'tooltip' && tooltipAttr === 'title' && tooltipVal) {
      return {
        locatorHint: `title=${JSON.stringify(tooltipVal)}`,
        baseKey: stableId ? `${zone}|id:${stableId}` : `${zone}|title:${role}:${tooltipVal}`,
        testId: secondaryTestId,
        testIdAttr: secondaryTestAttr,
      };
    }
    if (source === 'icon_class' || source === 'tooltip' || source === 'attr') {
      const execHint = cssFallback ? `css=${cssFallback}` : (stableId ? `css=#${stableId}` : `role=${role}`);
      return {
        locatorHint: execHint,
        baseKey: stableId ? `${zone}|id:${stableId}` : `${zone}|css:${cssFallback || (role + ':' + name)}`,
        testId: secondaryTestId,
        testIdAttr: secondaryTestAttr,
      };
    }
    if (role === 'text' && name) {
      return {
        locatorHint: `text=${JSON.stringify(name)}`,
        baseKey: stableId ? `${zone}|id:${stableId}` : `${zone}|text:${name}`,
        testId: secondaryTestId,
        testIdAttr: secondaryTestAttr,
      };
    }
    if (name && (source === 'aria' || source === 'text' || source === 'svg_title')) {
      return {
        locatorHint: `role=${role}[name=${JSON.stringify(name)}]`,
        baseKey: stableId ? `${zone}|id:${stableId}` : `${zone}|role:${role}:${name}`,
        testId: secondaryTestId,
        testIdAttr: secondaryTestAttr,
      };
    }
    if (cssFallback) {
      return {
        locatorHint: `css=${cssFallback}`,
        baseKey: stableId ? `${zone}|id:${stableId}` : `${zone}|css:${cssFallback}`,
        testId: secondaryTestId,
        testIdAttr: secondaryTestAttr,
      };
    }
    return {
      locatorHint: `role=${role}`,
      baseKey: `${zone}|role:${role}`,
      testId: secondaryTestId,
      testIdAttr: secondaryTestAttr,
    };
  }

  const candidates = Array.from(document.querySelectorAll(CANDIDATE_SELECTOR));
  const namedLinkHrefs = new Set();
  for (const el of candidates) {
    if (el.tagName.toLowerCase() === 'a' && el.hasAttribute('href') && !isHiddenInAncestry(el)) {
      const href = cleanText(el.getAttribute('href'));
      if (href && (visibleTextExcludingSvg(el) || cleanText(el.getAttribute('aria-label')))) {
        namedLinkHrefs.add(href);
      }
    }
  }
  const collectedSet = new Set();
  const collectedTextKeys = new Set();
  let hiddenCount = 0;
  let occludedCount = 0;
  let offscreenCount = 0;
  const rawVisible = [];
  const keyCounts = new Map();

  for (const el of candidates) {
    if (el.tagName.toLowerCase() === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'hidden') {
      continue;
    }
    if (isHiddenInAncestry(el)) {
      hiddenCount += 1;
      continue;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) {
      hiddenCount += 1;
      continue;
    }
    const vis = classifyVisibility(el, rect);
    if (vis.status === 'hidden') {
      hiddenCount += 1;
      continue;
    }
    if (vis.status === 'occluded') {
      occludedCount += 1;
      continue;
    }
    if (vis.status === 'offscreen') {
      offscreenCount += 1;
    }

    const zone = resolveZone(el);
    const role = resolveRole(el);
    const nameInfo = resolveNameAndSource(el, role);
    const { name, source } = nameInfo;
    // Skip unnamed image-wrapper duplicate <a> links when a named accessible <a> with the same href exists
    if (role === 'link' && !name && source === 'none') {
      const href = cleanText(el.getAttribute('href'));
      if (href && namedLinkHrefs.has(href)) {
        continue;
      }
    }
    const states = extractStates(el, role);
    const scopeInfo = extractContainerScope(el);
    if (role === 'checkbox' || role === 'radio') {
      const lacksAccessibleName = !name || source === 'attr' || source === 'none';
      const inlineLbl = lacksAccessibleName ? extractInlineCheckableLabel(el) : '';
      if (inlineLbl) {
        states.context = inlineLbl;
      } else if (lacksAccessibleName && scopeInfo.containerText) {
        states.context = scopeInfo.containerText;
      }
    } else if (role === 'spinbutton' && (!name || source === 'attr' || source === 'none') && scopeInfo.containerText) {
      states.context = scopeInfo.containerText;
    }
    const bbox = [
      Math.round(rect.left),
      Math.round(rect.top),
      Math.round(rect.width),
      Math.round(rect.height),
    ];
    const tag = el.tagName.toLowerCase();
    const domPath = computeDomPath(el);
    const cssFallback = computeUniqueCssFallback(
      el,
      tag,
      nameInfo.iconClass || '',
      Boolean(nameInfo.iconOnSelf),
      nameInfo.tooltipAttr || '',
      nameInfo.tooltipVal || '',
      domPath
    );
    const { locatorHint, baseKey, testId, testIdAttr } = buildLocatorHintAndBaseKey(
      el,
      role,
      name,
      source,
      zone,
      cssFallback,
      nameInfo.tooltipAttr || '',
      nameInfo.tooltipVal || ''
    );
    const seen = (keyCounts.get(baseKey) || 0) + 1;
    keyCounts.set(baseKey, seen);
    const stableKey = seen === 1 ? baseKey : `${baseKey}#${seen}`;

    collectedSet.add(el);
    if (name) collectedTextKeys.add(`${zone}|${name.toLowerCase()}`);

    rawVisible.push({
      role,
      name,
      tag,
      zone,
      bbox,
      states,
      stable_key: stableKey,
      locator_hint: locatorHint,
      dom_path: domPath,
      name_source: source,
      css_fallback: cssFallback,
      test_id: testId,
      test_id_attr: testIdAttr,
      tooltip_attr: nameInfo.tooltipAttr || '',
      tooltip_val: nameInfo.tooltipVal || '',
      offscreen: vis.offscreen,
      container_role: scopeInfo.containerRole || '',
      container_text: scopeInfo.containerText || '',
    });
  }

  // Second pass: collect visible, non-empty HTML table & ARIA data-grid cells
  const cellCandidates = Array.from(document.querySelectorAll(TABLE_CELL_SELECTOR));
  for (const el of cellCandidates) {
    if (collectedSet.has(el)) continue;
    if (el.closest(INTERACTIVE_ANCESTOR_SELECTOR)) continue;
    if (isHiddenInAncestry(el)) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;

    const visText = visibleTextExcludingSvg(el);
    if (!visText || visText.length > 160) continue;

    // Skip cells whose sole visible content is already captured as interactive child control(s)
    const interactiveKids = Array.from(el.querySelectorAll(INTERACTIVE_ANCESTOR_SELECTOR)).filter(
      k => !isHiddenInAncestry(k)
    );
    if (interactiveKids.length > 0) {
      const interactiveText = cleanText(
        interactiveKids.map(k => visibleTextExcludingSvg(k)).filter(Boolean).join(' ')
      );
      if (interactiveText && interactiveText.toLowerCase() === visText.toLowerCase()) {
        continue;
      }
    }

    const cVis = classifyVisibility(el, rect);
    if (cVis.status === 'hidden' || cVis.status === 'occluded') continue;
    if (cVis.status === 'offscreen') offscreenCount += 1;

    const zone = resolveZone(el);
    const tag = el.tagName.toLowerCase();
    const explicitRole = cleanText(el.getAttribute('role')).split(/\s+/)[0].toLowerCase();
    const role = (tag === 'th' || explicitRole === 'columnheader') ? 'columnheader' : 'cell';
    const scopeInfo = extractContainerScope(el);
    const domPath = computeDomPath(el);
    const cssFallback = computeUniqueCssFallback(el, tag, '', false, '', '', domPath);
    const { locatorHint, baseKey, testId, testIdAttr } = buildLocatorHintAndBaseKey(
      el,
      role,
      visText,
      'text',
      zone,
      cssFallback,
      '',
      ''
    );
    const seen = (keyCounts.get(baseKey) || 0) + 1;
    keyCounts.set(baseKey, seen);
    const stableKey = seen === 1 ? baseKey : `${baseKey}#${seen}`;

    collectedSet.add(el);
    collectedTextKeys.add(`${zone}|${visText.toLowerCase()}`);

    rawVisible.push({
      role,
      name: visText,
      tag,
      zone,
      bbox: [
        Math.round(rect.left),
        Math.round(rect.top),
        Math.round(rect.width),
        Math.round(rect.height),
      ],
      states: {},
      stable_key: stableKey,
      locator_hint: locatorHint,
      dom_path: domPath,
      name_source: 'text',
      css_fallback: cssFallback,
      test_id: testId,
      test_id_attr: testIdAttr,
      tooltip_attr: '',
      tooltip_val: '',
      offscreen: cVis.offscreen,
      container_role: scopeInfo.containerRole || '',
      container_text: scopeInfo.containerText || '',
    });
  }

  // Visible leaf text nodes are extracted natively from Playwright's Chromium `aria_snapshot()` in Python.
  const items = rawVisible.map((item, idx) => ({
    node_id: `x${idx + 1}`,
    ...item,
  }));

  const scrollHeight = Math.round(
    Math.max(
      document.documentElement ? document.documentElement.scrollHeight : 0,
      document.body ? document.body.scrollHeight : 0,
      vh
    )
  );
  return {
    url: window.location.href,
    title: document.title || '',
    viewport: [vw, vh],
    excluded_hidden_count: hiddenCount,
    excluded_occluded_count: occludedCount,
    offscreen_count: offscreenCount,
    scroll_y: Math.round(window.scrollY || window.pageYOffset || 0),
    scroll_height: scrollHeight,
    viewport_height: vh,
    elements: items,
  };
}
"""


_ARIA_TEXT_LINE_RE = re.compile(
    r"^(\s*)-\s+(text|strong|emphasis|paragraph|generic|status|alert|listitem|term|definition|blockquote)\s*:\s*(.+?)\s*$"
)
_ARIA_LANDMARK_RE = re.compile(r"^(\s*)-\s+(dialog|alertdialog|banner|navigation|complementary|contentinfo|main)\b")
_ARIA_INTERACTIVE_PARENT_RE = re.compile(
    r"^(\s*)-\s+(button|link|textbox|searchbox|combobox|listbox|option|checkbox|radio|switch|menuitem|tab|heading|cell|columnheader)\b"
)


def _unquote_aria_val(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        try:
            return str(json.loads(s))
        except Exception:
            return s[1:-1]
    return s


def _extract_aria_text_elements(
    aria_yaml: str,
    existing_elements: list[XRayElement],
    *,
    max_text_nodes: int = 80,
) -> list[XRayElement]:
    """Extract visible text nodes directly from Playwright's native Chromium `aria_snapshot()`."""
    if not aria_yaml:
        return []

    existing_texts: set[str] = {el.name.strip().lower() for el in existing_elements if (el.name or "").strip()}
    # Also map existing landmark zones so modal-occluded pages don't leak background text
    has_modal = any(el.zone == "modal" for el in existing_elements)
    zone_stack: list[tuple[int, ScreenZone]] = [(-1, "main")]
    skip_until_indent: int | None = None
    inline_run: list[tuple[int, ScreenZone, str]] = []
    collected: list[tuple[ScreenZone, str, str]] = []  # (zone, role, text)

    def _flush_inline_run() -> None:
        nonlocal inline_run
        if len(inline_run) >= 2:
            joined = " ".join(t for _, _, t in inline_run).strip()
            joined = re.sub(r"\s+", " ", joined)
            if 2 <= len(joined) <= 160:
                collected.append((inline_run[0][1], "text", joined))
        inline_run = []

    for raw_line in aria_yaml.splitlines():
        if not raw_line.strip():
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if skip_until_indent is not None:
            if indent > skip_until_indent:
                continue
            skip_until_indent = None

        while len(zone_stack) > 1 and indent <= zone_stack[-1][0]:
            zone_stack.pop()

        m_lm = _ARIA_LANDMARK_RE.match(raw_line)
        if m_lm:
            _flush_inline_run()
            lm = m_lm.group(2)
            z: ScreenZone = (
                "modal"
                if lm in ("dialog", "alertdialog")
                else ("header" if lm == "banner" else ("sidebar" if lm == "complementary" else ("footer" if lm == "contentinfo" else "main")))
            )
            zone_stack.append((indent, z))
            # Landmarks with a single leaf text child render inline in Playwright aria_snapshot, e.g. `- banner: Order Information`
            rest_after_lm = raw_line[m_lm.end():].strip()
            if rest_after_lm.startswith(":"):
                inline_val = re.sub(r"\s+", " ", _unquote_aria_val(rest_after_lm[1:].strip())).strip()
                if inline_val and not inline_val.startswith("/") and 2 <= len(inline_val) <= 160:
                    if not (has_modal and z != "modal"):
                        collected.append((z, "text", inline_val))
            continue

        if _ARIA_INTERACTIVE_PARENT_RE.match(raw_line):
            _flush_inline_run()
            skip_until_indent = indent
            continue

        m_txt = _ARIA_TEXT_LINE_RE.match(raw_line)
        if m_txt:
            kind = m_txt.group(2)
            val = re.sub(r"\s+", " ", _unquote_aria_val(m_txt.group(3))).strip()
            if not val or val.startswith("/") or len(val) < 2 or len(val) > 160:
                _flush_inline_run()
                continue
            cur_zone = zone_stack[-1][1]
            if has_modal and cur_zone != "modal":
                _flush_inline_run()
                continue
            role = "alert" if kind == "alert" else ("status" if kind == "status" else "text")
            if kind in ("text", "strong", "emphasis"):
                if inline_run and inline_run[-1][0] == indent and inline_run[-1][1] == cur_zone:
                    inline_run.append((indent, cur_zone, val))
                else:
                    _flush_inline_run()
                    inline_run = [(indent, cur_zone, val)]
            else:
                _flush_inline_run()
            collected.append((cur_zone, role, val))
        else:
            _flush_inline_run()

    _flush_inline_run()

    added: list[XRayElement] = []
    seen_lower: set[str] = set(existing_texts)
    next_idx = len(existing_elements) + 1
    for z, role, txt in collected:
        low = txt.lower()
        if low in seen_lower:
            continue
        seen_lower.add(low)
        added.append(
            XRayElement(
                node_id=f"x{next_idx}",
                role=role,
                name=txt,
                tag="text",
                zone=z,
                bbox=(0, 0, 0, 0),
                states={},
                stable_key=f"{z}|text:{txt}",
                locator_hint=f"text={json.dumps(txt, ensure_ascii=False)}",
                dom_path="",
                name_source="text",
                css_fallback="",
            )
        )
        next_idx += 1
        if len(added) >= max_text_nodes:
            break
    return added


async def capture_som_screenshot_base64(page: Any, elements: list[XRayElement]) -> str:
    """Inject temporary numbered Set-of-Marks badges (`x1..xN`), capture PNG base64, and clean up in `finally`."""
    marks = [
        {"id": el.node_id, "x": el.bbox[0], "y": el.bbox[1], "w": el.bbox[2], "h": el.bbox[3]}
        for el in elements
        if el.offscreen is None and el.bbox[2] >= 2 and el.bbox[3] >= 2 and el.role != "text"
    ][:60]
    inject_js = """(marks) => {
      const existing = document.getElementById('__qa_som_overlay__');
      if (existing) existing.remove();
      const root = document.createElement('div');
      root.id = '__qa_som_overlay__';
      root.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
      for (const m of marks) {
        const box = document.createElement('div');
        box.style.cssText = `position:fixed;left:${m.x}px;top:${m.y}px;width:${m.w}px;height:${m.h}px;border:2px solid #ff2d55;box-sizing:border-box;pointer-events:none;`;
        const lbl = document.createElement('span');
        lbl.textContent = m.id;
        lbl.style.cssText = 'position:absolute;left:-2px;top:-16px;background:#ff2d55;color:#fff;font:bold 11px monospace;padding:1px 4px;border-radius:2px;line-height:1.1;white-space:nowrap;';
        box.appendChild(lbl);
        root.appendChild(box);
      }
      document.documentElement.appendChild(root);
    }"""
    cleanup_js = """() => {
      const el = document.getElementById('__qa_som_overlay__');
      if (el) el.remove();
    }"""
    try:
        await page.evaluate(inject_js, marks)
        png_bytes = await page.screenshot(type="png")
        return base64.b64encode(png_bytes).decode("ascii")
    finally:
        try:
            await page.evaluate(cleanup_js)
        except Exception:
            pass


async def capture_xray_snapshot(page: Any) -> XRaySnapshot:
    """Capture a Playwright-native `aria_snapshot()` + thin live metadata probe XRaySnapshot."""
    raw_aria = ""
    try:
        raw_aria = await page.locator("body").aria_snapshot()
    except Exception:
        raw_aria = ""
    raw = await page.evaluate(_XRAY_CAPTURE_JS)
    elements = [
        XRayElement(
            node_id=str(item["node_id"]),
            role=str(item["role"]),
            name=str(item["name"]),
            tag=str(item["tag"]),
            zone=item["zone"],
            bbox=(
                int(item["bbox"][0]),
                int(item["bbox"][1]),
                int(item["bbox"][2]),
                int(item["bbox"][3]),
            ),
            states=dict(item.get("states") or {}),
            stable_key=str(item.get("stable_key") or ""),
            locator_hint=str(item.get("locator_hint") or ""),
            dom_path=str(item.get("dom_path") or ""),
            name_source=item.get("name_source") or "text",
            css_fallback=str(item.get("css_fallback") or ""),
            test_id=str(item.get("test_id") or ""),
            test_id_attr=str(item.get("test_id_attr") or ""),
            tooltip_attr=str(item.get("tooltip_attr") or ""),
            tooltip_val=str(item.get("tooltip_val") or ""),
            offscreen=item.get("offscreen") or None,
            container_role=str(item.get("container_role") or ""),
            container_text=str(item.get("container_text") or ""),
        )
        for item in (raw.get("elements") or [])
    ]
    aria_text_nodes = _extract_aria_text_elements(raw_aria, elements)
    elements.extend(aria_text_nodes)
    vp = raw.get("viewport") or [1280, 720]
    return XRaySnapshot(
        url=str(raw.get("url") or ""),
        title=str(raw.get("title") or ""),
        viewport=(int(vp[0]), int(vp[1])),
        elements=elements,
        excluded_hidden_count=int(raw.get("excluded_hidden_count") or 0),
        excluded_occluded_count=int(raw.get("excluded_occluded_count") or 0),
        offscreen_count=int(raw.get("offscreen_count") or 0),
        scroll_y=int(raw.get("scroll_y") or 0),
        scroll_height=int(raw.get("scroll_height") or int(vp[1])),
        viewport_height=int(raw.get("viewport_height") or int(vp[1])),
        aria_snapshot=raw_aria[:8000],
    )


async def resolve_xray_locator(page: Any, element: XRayElement) -> tuple[Any, str]:
    """Resolve an XRayElement to a live-verified Playwright Locator with count() == 1.

    Strict Semantic Locator Priority (passes AST Rule 2 without raw CSS / `[data-test]`):
      1. `data-testid` ONLY -> `getByTestId(...)`
      2. Semantic ARIA `getByRole(role, { name, exact: true })` (or zone-scoped / bare live-region role)
      3. `getByLabel(...)` / `getByPlaceholder(...)` / `getByTitle(...)`
      4. `getByText(..., { exact: true })` for non-interactive content (`text`, `heading`, `cell`, `columnheader`, `alert`, `status`)
      5. Container-scoped semantic disambiguation (`getByRole(container).filter({ hasText }).getByRole(child)` / `.getByText(...)`)
      6. Last resort ONLY: `css_fallback` / secondary attribute selector
    """
    candidates: list[tuple[Any, str]] = []

    # Priority 1: data-testid ONLY (never [data-test=...])
    if element.test_id and (element.test_id_attr or "data-testid") == "data-testid":
        candidates.append((page.get_by_test_id(element.test_id), f'testid="{element.test_id}"'))

    # Priority 2: Semantic ARIA role + accessible name
    if element.role != "text" and element.name_source in _ARIA_ACCESSIBLE_NAME_SOURCES and element.name:
        if element.name_source == "label":
            candidates.append((page.get_by_label(element.name, exact=True), f'label="{element.name}"'))
        candidates.append(
            (
                page.get_by_role(element.role, name=element.name, exact=True),
                f'role={element.role}[name="{element.name}"]',
            )
        )
        candidates.append(
            (
                page.get_by_role(element.role).filter(has_text=element.name),
                f'role={element.role}[filter="{element.name}"]',
            )
        )
        zone_role_map = {"modal": "dialog", "header": "banner", "sidebar": "complementary", "footer": "contentinfo"}
        z_role = zone_role_map.get(element.zone)
        if z_role:
            candidates.append(
                (
                    page.get_by_role(z_role).get_by_role(element.role, name=element.name, exact=True),
                    f'zone={z_role}>>role={element.role}[name="{element.name}"]',
                )
            )

    # Bare live-region / landmark roles when uniquely present
    if element.role in ("alert", "status", "dialog", "alertdialog"):
        candidates.append((page.get_by_role(element.role), f"role={element.role}"))

    # Priority 3: getByLabel / getByPlaceholder / getByTitle
    if element.name_source == "placeholder" and element.name:
        candidates.append((page.get_by_placeholder(element.name, exact=True), f'placeholder="{element.name}"'))
    elif element.name_source == "tooltip" and element.tooltip_attr == "title" and element.tooltip_val:
        candidates.append((page.get_by_title(element.tooltip_val, exact=True), f'title="{element.tooltip_val}"'))

    # Priority 4: getByText for non-interactive content nodes
    if element.role in ("text", "heading", "cell", "columnheader", "alert", "status") and element.name:
        candidates.append((page.get_by_text(element.name, exact=True), f'text="{element.name}"'))

    # Priority 5: Scoped semantic container disambiguation (ZERO raw CSS!)
    scoped_group_candidates: list[tuple[Any, str]] = []
    if element.container_role and element.container_text:
        c_role = element.container_role
        c_text = element.container_text
        if element.role != "text" and element.name and element.name_source in _ARIA_ACCESSIBLE_NAME_SOURCES:
            g_loc = page.get_by_role(c_role).filter(has_text=c_text).get_by_role(element.role, name=element.name, exact=True)
            g_spec = f'role={c_role}[filter="{c_text}"]>>role={element.role}[name="{element.name}"]'
            candidates.append((g_loc, g_spec))
            scoped_group_candidates.append((g_loc, g_spec))
        if element.role != "text":
            g_loc2 = page.get_by_role(c_role).filter(has_text=c_text).get_by_role(element.role)
            g_spec2 = f'role={c_role}[filter="{c_text}"]>>role={element.role}'
            candidates.append((g_loc2, g_spec2))
            scoped_group_candidates.append((g_loc2, g_spec2))
        if element.name:
            candidates.append(
                (
                    page.get_by_role(c_role).filter(has_text=c_text).get_by_text(element.name, exact=True),
                    f'role={c_role}[filter="{c_text}"]>>text="{element.name}"',
                )
            )

    # First evaluate all semantic Priorities 1-5 strictly before trying scoped .nth(idx) or CSS fallback
    for loc, spec in candidates:
        try:
            if await loc.count() == 1:
                return loc, spec
        except Exception:
            continue

    # Priority 5b: Scoped semantic container .nth(idx) when multiple identical-role controls share one container
    if element.css_fallback and scoped_group_candidates:
        for g_loc, g_spec in scoped_group_candidates:
            try:
                cnt = await g_loc.count()
                if cnt > 1:
                    matched_idx = await g_loc.evaluate_all(
                        "(els, sel) => { const t = document.querySelector(sel); return t ? els.indexOf(t) : -1; }",
                        element.css_fallback,
                    )
                    if isinstance(matched_idx, int) and 0 <= matched_idx < cnt:
                        nth_loc = g_loc.nth(matched_idx)
                        if await nth_loc.count() == 1:
                            return nth_loc, f"{g_spec}>>nth={matched_idx}"
            except Exception:
                continue

    # Priority 6: Last-resort CSS fallback (only if ALL semantic locators Priorities 1-5b failed)
    fallback_candidates: list[tuple[Any, str]] = []
    if element.name_source == "tooltip" and element.tooltip_attr and element.tooltip_val and element.tooltip_attr != "title":
        sel = f'{element.tag}[{element.tooltip_attr}="{element.tooltip_val}"]'
        fallback_candidates.append((page.locator(sel), f"css={sel}"))
    if element.test_id and element.test_id_attr and element.test_id_attr != "data-testid":
        sel = f'[{element.test_id_attr}="{element.test_id}"]'
        fallback_candidates.append((page.locator(sel), f"css={sel}"))
    if element.css_fallback:
        fallback_candidates.append((page.locator(element.css_fallback), f"css={element.css_fallback}"))

    for loc, spec in fallback_candidates:
        try:
            if await loc.count() == 1:
                return loc, spec
        except Exception:
            continue

    raise ValueError(
        f"Failed to resolve unique live locator (count()==1) for node {element.node_id} "
        f"(role={element.role!r}, name={element.name!r}, source={element.name_source!r}, hint={element.locator_hint!r})"
    )


def _is_static_asset_request(url: str, resource_type: str = "") -> bool:
    if not url or url.startswith(("data:", "blob:", "about:")):
        return True
    if resource_type.lower() in _STATIC_RESOURCE_TYPES:
        return True
    path = urlsplit(url).path.lower()
    return path.endswith(_STATIC_ASSET_EXTENSIONS)


def _compact_url_path(url: str) -> str:
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        q = parts.query if len(parts.query) <= 60 else f"{parts.query[:57]}..."
        return f"{path}?{q}"
    return path


class PageTelemetryTracker:
    """Lightweight Playwright event tracker for API settle detection and console/page error capture."""

    def __init__(self, page: Any | None = None, *, ignore_static_assets: bool = True) -> None:
        self._page: Any | None = None
        self._ignore_static_assets = ignore_static_assets
        self._in_flight: set[Any] = set()
        self._req_start_ts: dict[Any, float] = {}
        self._last_activity_ts: float = time.monotonic()

        self._responses: list[NetworkResponseEvent] = []
        self._failed_requests: list[NetworkFailureEvent] = []
        self._console_errors: list[str] = []
        self._page_errors: list[str] = []

        if page is not None:
            self.attach(page)

    @property
    def in_flight_requests(self) -> int:
        return len(self._in_flight)

    def _should_track_request(self, req: Any) -> bool:
        url = getattr(req, "url", "") or ""
        if not self._ignore_static_assets:
            return not url.startswith(("data:", "blob:", "about:"))
        rtype = ""
        try:
            rtype = req.resource_type or ""
        except Exception:
            rtype = ""
        return not _is_static_asset_request(url, rtype)

    def attach(self, page: Any) -> "PageTelemetryTracker":
        if self._page is not None:
            self.detach()
        self._page = page
        page.on("request", self._on_request)
        page.on("response", self._on_response)
        page.on("requestfinished", self._on_request_finished)
        page.on("requestfailed", self._on_request_failed)
        page.on("console", self._on_console)
        page.on("pageerror", self._on_page_error)
        return self

    def detach(self) -> None:
        if self._page is None:
            return
        page = self._page
        self._page = None
        for evt, fn in (
            ("request", self._on_request),
            ("response", self._on_response),
            ("requestfinished", self._on_request_finished),
            ("requestfailed", self._on_request_failed),
            ("console", self._on_console),
            ("pageerror", self._on_page_error),
        ):
            try:
                page.remove_listener(evt, fn)
            except Exception:
                pass
        self._in_flight.clear()
        self._req_start_ts.clear()

    def _on_request(self, req: Any) -> None:
        if not self._should_track_request(req):
            return
        now = time.monotonic()
        self._in_flight.add(req)
        self._req_start_ts[req] = now
        self._last_activity_ts = now

    def _on_response(self, resp: Any) -> None:
        req = getattr(resp, "request", None)
        if req is not None and not self._should_track_request(req):
            return
        if req is None and self._ignore_static_assets and _is_static_asset_request(getattr(resp, "url", "")):
            return
        now = time.monotonic()
        start = self._req_start_ts.get(req, now)
        duration_ms = max(0, int(round((now - start) * 1000)))
        method = (getattr(req, "method", "GET") or "GET").upper()
        url = getattr(resp, "url", "") or getattr(req, "url", "") or ""
        status = int(getattr(resp, "status", 0) or 0)
        self._responses.append(
            NetworkResponseEvent(
                method=method,
                path=_compact_url_path(url),
                status=status,
                ok=200 <= status < 400,
                duration_ms=duration_ms,
                url=url,
            )
        )
        self._last_activity_ts = now

    def _on_request_finished(self, req: Any) -> None:
        if req in self._in_flight:
            self._in_flight.discard(req)
            self._req_start_ts.pop(req, None)
            self._last_activity_ts = time.monotonic()

    def _on_request_failed(self, req: Any) -> None:
        tracked = req in self._in_flight or self._should_track_request(req)
        self._in_flight.discard(req)
        self._req_start_ts.pop(req, None)
        if not tracked:
            return
        now = time.monotonic()
        self._last_activity_ts = now
        failure = getattr(req, "failure", None)
        if callable(failure):
            failure = failure()
        if isinstance(failure, dict):
            err_text = str(failure.get("errorText") or "request_failed")
        elif failure is not None:
            err_text = str(failure)
        else:
            err_text = "request_failed"
        url = getattr(req, "url", "") or ""
        method = (getattr(req, "method", "GET") or "GET").upper()
        self._failed_requests.append(
            NetworkFailureEvent(
                method=method,
                path=_compact_url_path(url),
                error_text=err_text,
                url=url,
            )
        )

    def _on_console(self, msg: Any) -> None:
        mtype = (getattr(msg, "type", "") or "").lower()
        if callable(getattr(msg, "type", None)):
            mtype = str(msg.type()).lower()
        if mtype == "error":
            txt = getattr(msg, "text", "")
            txt = txt() if callable(txt) else str(txt)
            txt = txt.strip()
            if txt:
                self._console_errors.append(txt[:300])

    def _on_page_error(self, exc: Any) -> None:
        txt = str(exc).strip()
        if txt:
            first_line = txt.splitlines()[0].strip()
            self._page_errors.append(first_line[:300])

    async def wait_for_settle(
        self,
        page: Any | None = None,
        quiet_ms: int = 250,
        timeout_ms: int = 4000,
    ) -> bool:
        """Wait deterministically until tracked in-flight requests stay at 0 for `quiet_ms`."""
        _ = page  # Accepted for explicit caller ergonomics; events bind via attached page listeners.
        start = time.monotonic()
        quiet_s = max(0.0, quiet_ms / 1000.0)
        timeout_s = max(quiet_s, timeout_ms / 1000.0)
        poll_s = min(0.025, max(0.005, quiet_s / 5.0)) if quiet_s > 0 else 0.01

        while True:
            now = time.monotonic()
            anchor = max(start, self._last_activity_ts)
            if len(self._in_flight) == 0 and (now - anchor) >= quiet_s:
                return True
            if (now - start) >= timeout_s:
                return False
            await asyncio.sleep(poll_s)

    def drain_step_telemetry(self) -> StepTelemetry:
        """Return and clear all network/console/page events accumulated since the previous drain."""
        step = StepTelemetry(
            responses=list(self._responses),
            failed_requests=list(self._failed_requests),
            console_errors=list(self._console_errors),
            page_errors=list(self._page_errors),
        )
        self._responses.clear()
        self._failed_requests.clear()
        self._console_errors.clear()
        self._page_errors.clear()
        return step


def _diff_element_pair(before_el: XRayElement, after_el: XRayElement) -> dict[str, tuple[Any, Any]]:
    changes: dict[str, tuple[Any, Any]] = {}
    if before_el.name != after_el.name:
        changes["name"] = (before_el.name, after_el.name)
    if before_el.role != after_el.role:
        changes["role"] = (before_el.role, after_el.role)
    all_state_keys = sorted(set(before_el.states.keys()) | set(after_el.states.keys()))
    for k in all_state_keys:
        b_val = before_el.states.get(k)
        a_val = after_el.states.get(k)
        if b_val != a_val:
            changes[k] = (b_val, a_val)
    return changes


def compute_xray_diff(
    before: XRaySnapshot,
    after: XRaySnapshot,
    telemetry: StepTelemetry | None = None,
) -> XRayDiff:
    """Compute a compact, deterministic structural diff between two XRaySnapshots."""
    url_changed = (before.url, after.url) if before.url != after.url else None
    title_changed = (before.title, after.title) if before.title != after.title else None

    before_by_key: dict[str, XRayElement] = {el.stable_key: el for el in before.elements}
    after_by_key: dict[str, XRayElement] = {el.stable_key: el for el in after.elements}

    matched_before_keys: set[str] = set()
    matched_after_keys: set[str] = set()
    changed: list[ElementMutation] = []

    # Pass 1: Match by stable identity key.
    for key, a_el in after_by_key.items():
        b_el = before_by_key.get(key)
        if b_el is None:
            continue
        matched_before_keys.add(key)
        matched_after_keys.add(key)
        delta = _diff_element_pair(b_el, a_el)
        if delta:
            changed.append(
                ElementMutation(
                    node_id=a_el.node_id,
                    role=a_el.role,
                    zone=a_el.zone,
                    before_name=b_el.name,
                    after_name=a_el.name,
                    changes=delta,
                )
            )

    # Pass 2: On same-route mutations, pair remaining unmatched elements that occupy the exact same
    # (zone, role, dom_path) slot (e.g. a button toggling its label from "Close issue" to "Reopen issue").
    same_route = urlsplit(before.url).path == urlsplit(after.url).path
    if same_route:
        unmatched_before_slots: dict[tuple[str, str, str], list[XRayElement]] = {}
        for b_el in before.elements:
            if b_el.stable_key in matched_before_keys or not b_el.dom_path:
                continue
            slot = (b_el.zone, b_el.role, b_el.dom_path)
            unmatched_before_slots.setdefault(slot, []).append(b_el)

        for a_el in after.elements:
            if a_el.stable_key in matched_after_keys or not a_el.dom_path:
                continue
            slot = (a_el.zone, a_el.role, a_el.dom_path)
            candidates = unmatched_before_slots.get(slot)
            if not candidates or len(candidates) != 1:
                continue
            b_el = candidates[0]
            if abs(b_el.bbox[0] - a_el.bbox[0]) <= 200 and abs(b_el.bbox[1] - a_el.bbox[1]) <= 200:
                unmatched_before_slots.pop(slot, None)
                matched_before_keys.add(b_el.stable_key)
                matched_after_keys.add(a_el.stable_key)
                delta = _diff_element_pair(b_el, a_el)
                if delta:
                    changed.append(
                        ElementMutation(
                            node_id=a_el.node_id,
                            role=a_el.role,
                            zone=a_el.zone,
                            before_name=b_el.name,
                            after_name=a_el.name,
                            changes=delta,
                        )
                    )

    added = [el for el in after.elements if el.stable_key not in matched_after_keys]
    removed = [el for el in before.elements if el.stable_key not in matched_before_keys]

    non_get_fired = bool(telemetry and telemetry.has_non_get_response)
    has_meaningful_delta = bool(
        url_changed is not None
        or added
        or removed
        or changed
        or non_get_fired
    )

    return XRayDiff(
        url_changed=url_changed,
        title_changed=title_changed,
        added=added,
        removed=removed,
        changed=changed,
        non_get_api_fired=non_get_fired,
        has_meaningful_delta=has_meaningful_delta,
    )


def _format_states(states: dict[str, Any], offscreen: str | None = None) -> str:
    parts: list[str] = []
    for k, v in states.items():
        display_k = "value" if k == "current_value" else k
        if isinstance(v, bool):
            parts.append(f"{display_k}={str(v).lower()}")
        elif isinstance(v, list):
            rendered = ", ".join(json.dumps(str(item), ensure_ascii=False) for item in v)
            parts.append(f"{display_k}=[{rendered}]")
        else:
            parts.append(f'{display_k}="{v}"')
    if offscreen:
        parts.append(f'offscreen="{offscreen}"')
    if not parts:
        return ""
    return " {" + ", ".join(parts) + "}"


def format_for_llm(
    snapshot: XRaySnapshot,
    diff: XRayDiff | None = None,
    telemetry: StepTelemetry | None = None,
    *,
    max_elements: int = 80,
) -> str:
    """Render XRaySnapshot, mutation diff, and network/console telemetry into a token-efficient text prompt."""
    lines: list[str] = [
        (
            f'[PAGE] url={snapshot.url} | title="{snapshot.title}" '
            f"| visible={len(snapshot.elements)} (offscreen={snapshot.offscreen_count}) "
            f"| scroll={snapshot.scroll_y}/{snapshot.scroll_height} (vh={snapshot.viewport_height}) "
            f"| excluded={snapshot.excluded_total} "
            f"(hidden={snapshot.excluded_hidden_count}, occluded={snapshot.excluded_occluded_count})"
        )
    ]

    if telemetry and (
        telemetry.responses
        or telemetry.failed_requests
        or telemetry.console_errors
        or telemetry.page_errors
    ):
        lines.append("[TELEMETRY]")
        if telemetry.responses or telemetry.failed_requests:
            net_items = [
                f"{r.method} {r.path} -> {r.status} {'OK' if r.ok else 'ERR'} ({r.duration_ms}ms)"
                for r in telemetry.responses
            ]
            net_items.extend(
                f"{f.method} {f.path} -> FAILED ({f.error_text})"
                for f in telemetry.failed_requests
            )
            lines.append("  NET: " + " | ".join(net_items))
        if telemetry.console_errors or telemetry.page_errors:
            err_items = [f"console: {e}" for e in telemetry.console_errors]
            err_items.extend(f"pageerror: {e}" for e in telemetry.page_errors)
            lines.append("  ERR: " + " | ".join(err_items))

    if diff is not None:
        lines.append(f"[DIFF] meaningful_delta={str(diff.has_meaningful_delta).lower()}")
        if diff.url_changed:
            lines.append(f"  url: {diff.url_changed[0]} -> {diff.url_changed[1]}")
        for m in diff.changed:
            change_summary = ", ".join(f"{k}: {v[0]!r}->{v[1]!r}" for k, v in m.changes.items())
            lines.append(f'  ~ {m.node_id} [{m.role}] "{m.after_name}" (zone={m.zone}) [{change_summary}]')
        for a in diff.added:
            lines.append(f'  + {a.node_id} [{a.role}] "{a.name}" (zone={a.zone})')
        for r in diff.removed:
            lines.append(f'  - [{r.role}] "{r.name}" (zone={r.zone})')

    diff_node_ids: set[str] = set()
    if diff is not None:
        diff_node_ids.update(a.node_id for a in diff.added)
        diff_node_ids.update(m.node_id for m in diff.changed)

    eff_cap = max(1, int(max_elements))
    omitted_by_zone: dict[ScreenZone, int] = {z: 0 for z in _ZONE_DISPLAY_ORDER}
    if len(snapshot.elements) <= eff_cap:
        selected_elements = list(snapshot.elements)
    else:
        def _priority_key(pair: tuple[int, XRayElement]) -> tuple[int, int]:
            idx, el = pair
            if el.zone == "modal":
                tier = 0
            elif el.role in ("alert", "status"):
                tier = 1
            elif el.node_id in diff_node_ids:
                tier = 2
            elif el.role in _INTERACTIVE_PRIORITY_ROLES:
                tier = 3
            else:
                tier = 4
            return (tier, idx)

        ranked = sorted(enumerate(snapshot.elements), key=_priority_key)
        keep_indices = {idx for idx, _ in ranked[:eff_cap]}
        selected_elements = []
        for idx, el in enumerate(snapshot.elements):
            if idx in keep_indices:
                selected_elements.append(el)
            else:
                omitted_by_zone[el.zone] = omitted_by_zone.get(el.zone, 0) + 1

    by_zone: dict[ScreenZone, list[XRayElement]] = {z: [] for z in _ZONE_DISPLAY_ORDER}
    for el in selected_elements:
        by_zone.setdefault(el.zone, []).append(el)

    lines.append("[ZONES]")
    for zone in _ZONE_DISPLAY_ORDER:
        z_items = by_zone.get(zone) or []
        omitted = omitted_by_zone.get(zone, 0)
        if not z_items and not omitted:
            continue
        lines.append(f"  [{zone.upper()}]")
        for el in z_items:
            x, y, w, h = el.bbox
            state_str = _format_states(el.states, offscreen=el.offscreen)
            lines.append(
                f'    {el.node_id} [{el.role}] "{el.name}"{state_str} '
                f"[{x},{y},{w},{h}] {el.locator_hint}"
            )
        if omitted > 0:
            lines.append(f"    ... (+{omitted} omitted in {zone})")

    return "\n".join(lines)
