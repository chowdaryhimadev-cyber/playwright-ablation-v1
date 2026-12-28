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
class DialogEvent:
    """Native JavaScript dialog (`alert`, `confirm`, `prompt`, `beforeunload`) observed and accepted during a step."""

    dialog_type: str
    message: str


@dataclass(frozen=True)
class PageErrorEvent:
    """Structured uncaught `pageerror` event with originating script URL and first-party classification."""

    message: str
    stack: str = ""
    script_url: str = ""
    is_first_party: bool = False


_STACK_URL_RE = re.compile(r"https?://[^\s\)\]'\"<>]+", re.IGNORECASE)


def extract_script_url_from_stack(stack: str) -> str:
    """Extract the first originating script URL from a JavaScript error stack trace."""
    m = _STACK_URL_RE.search(stack or "")
    if not m:
        return ""
    raw = m.group(0).rstrip(".,;:")
    return re.sub(r":\d+(?::\d+)?$", "", raw)


def _registrable_host(host: str) -> str:
    h = (host or "").strip().lower().rstrip(".")
    if not h or h == "localhost" or re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", h):
        return h
    parts = h.split(".")
    if len(parts) <= 2:
        return h
    return ".".join(parts[-2:])


def is_same_registrable_origin(script_url: str, target_url: str) -> bool:
    """Return True iff `script_url` shares the same registrable host/origin as `target_url`."""
    if not script_url or not target_url:
        return False
    try:
        s_host = (urlsplit(script_url).hostname or "").strip().lower()
        t_host = (urlsplit(target_url).hostname or "").strip().lower()
        if not s_host or not t_host:
            return False
        if s_host == t_host:
            return True
        return _registrable_host(s_host) == _registrable_host(t_host)
    except Exception:
        return False


@dataclass(frozen=True)
class StepTelemetry:
    """Network responses, failed requests, native dialogs, and console/page errors drained after an action."""

    responses: list[NetworkResponseEvent] = field(default_factory=list)
    failed_requests: list[NetworkFailureEvent] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    page_error_events: list[PageErrorEvent] = field(default_factory=list)
    dialogs: list[DialogEvent] = field(default_factory=list)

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


_XRAY_METADATA_PROBE_JS = r"""
() => {
  const PROBE_SELECTOR = [
    'a', 'button', 'input', 'select', 'textarea',
    '[role="button"]', '[role="link"]', '[role="textbox"]', '[role="searchbox"]',
    '[role="combobox"]', '[role="listbox"]', '[role="menuitem"]', '[role="tab"]',
    '[role="checkbox"]', '[role="radio"]', '[role="switch"]', '[role="spinbutton"]',
    '[role="alert"]', '[role="status"]', '[aria-live]',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', '[role="heading"]',
    'td', 'th', '[role="cell"]', '[role="gridcell"]', '[role="columnheader"]'
  ].join(', ');

  const ICON_PREFIX_RE = /^(?:icons?|lucide|fa[srblt]?|bi|mdi|ri|ti|ph|octicons?|heroicons?|glyphicons?)[-_](.+)$/i;
  const ICON_NOISE = new Set(['fill','filled','outline','outlined','solid','regular','light','thin','duotone','sharp','sm','md','lg','xl','xs','fw','spin','pulse','1x','2x','3x','4x','icon','btn']);
  const MODAL_SEL = 'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]';
  const NON_TEXT_INPUTS = new Set(['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image', 'hidden']);

  const vw = Math.max(1, window.innerWidth || document.documentElement.clientWidth || 1280);
  const vh = Math.max(1, window.innerHeight || document.documentElement.clientHeight || 720);
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const isCheckable = (el) => el && el.tagName && el.tagName.toLowerCase() === 'input' && ['checkbox', 'radio'].includes((el.getAttribute('type') || '').toLowerCase());

  function isHidden(el) {
    const chk = isCheckable(el);
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const tag = cur.tagName.toLowerCase();
      if (cur.hidden || cur.hasAttribute('inert') || cur.getAttribute('aria-hidden') === 'true') return true;
      if (tag === 'dialog' && !cur.hasAttribute('open')) return true;
      if (tag === 'details' && !cur.hasAttribute('open') && cur !== el) {
        const sum = cur.querySelector(':scope > summary');
        if (!sum || !sum.contains(el)) return true;
      }
      const st = window.getComputedStyle(cur);
      if (st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse') return true;
      if (parseFloat(st.opacity) === 0 && !(cur === el && chk)) return true;
      cur = cur.parentElement;
    }
    return false;
  }

  const hasOpenModal = Array.from(document.querySelectorAll(MODAL_SEL)).some(m => {
    if (isHidden(m)) return false;
    const r = m.getBoundingClientRect();
    return r.width >= 2 && r.height >= 2;
  });

  function isHitOk(hit, el) {
    if (!hit) return false;
    if (hit === el || el.contains(hit)) return true;
    if (hit !== document.body && hit !== document.documentElement && hit.contains(el)) {
      if (window.getComputedStyle(el).pointerEvents !== 'none') return true;
    }
    if (isCheckable(el) && !(hasOpenModal && !el.closest(MODAL_SEL))) {
      const ht = hit.tagName ? hit.tagName.toLowerCase() : '';
      if (ht === 'label' && ((el.id && hit.getAttribute('for') === el.id) || hit.contains(el))) return true;
      if (el.parentElement && (hit === el.parentElement || el.parentElement.contains(hit))) return true;
    }
    return false;
  }

  function classifyVis(el, rect) {
    const ix0 = Math.max(0, rect.left), iy0 = Math.max(0, rect.top);
    const ix1 = Math.min(vw, rect.right), iy1 = Math.min(vh, rect.bottom);
    const iw = ix1 - ix0, ih = iy1 - iy0;
    if (iw >= 2 && ih >= 2) {
      const pts = [[0.5, 0.5], [0.25, 0.25], [0.75, 0.25], [0.25, 0.75], [0.75, 0.75]];
      for (const [fx, fy] of pts) {
        const hit = document.elementFromPoint(Math.min(vw - 1, Math.max(0, ix0 + iw * fx)), Math.min(vh - 1, Math.max(0, iy0 + ih * fy)));
        if (isHitOk(hit, el)) return { status: 'visible', offscreen: null };
      }
      return { status: 'occluded', offscreen: null };
    }
    if (rect.right <= 0 || rect.left >= vw) return { status: 'hidden', offscreen: null };
    if (hasOpenModal && !el.closest(MODAL_SEL)) return { status: 'occluded', offscreen: null };
    return { status: 'offscreen', offscreen: (rect.top + rect.height * 0.5) < 0 ? 'above' : 'below' };
  }

  function resolveZone(el) {
    if (el.closest(MODAL_SEL)) return 'modal';
    if (el.closest('header, [role="banner"]')) return 'header';
    if (el.closest('aside, [role="complementary"]')) return 'sidebar';
    if (el.closest('footer, [role="contentinfo"]')) return 'footer';
    const nav = el.closest('nav, [role="navigation"]');
    if (nav) {
      const nr = nav.getBoundingClientRect();
      if (nr.height > nr.width * 1.1 && nr.left <= vw * 0.25 && nr.right <= vw * 0.45) return 'sidebar';
      if (nr.top <= 160) return 'header';
    }
    return 'main';
  }

  function resolveRole(el) {
    const exp = clean(el.getAttribute('role')).split(/\s+/)[0].toLowerCase();
    if (exp) return exp;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return el.hasAttribute('href') ? 'link' : 'generic';
    if (tag === 'button') return 'button';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'select') return (el.multiple || (el.size && el.size > 1)) ? 'listbox' : 'combobox';
    if (/^h[1-6]$/.test(tag)) return 'heading';
    if (tag === 'th') return 'columnheader';
    if (tag === 'td') return 'cell';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'button' || t === 'submit' || t === 'reset') return 'button';
      if (t === 'checkbox' || t === 'radio') return t;
      if (t === 'search') return 'searchbox';
      if (t === 'number') return 'spinbutton';
      return 'textbox';
    }
    const live = clean(el.getAttribute('aria-live')).toLowerCase();
    return live === 'assertive' ? 'alert' : (live ? 'status' : tag);
  }

  function visText(el) {
    const clone = el.cloneNode(true);
    if (clone.querySelectorAll) {
      for (const bad of clone.querySelectorAll('svg, script, style, noscript')) bad.remove();
    }
    return clean(clone.textContent).slice(0, 140);
  }

  function extractIcon(el) {
    for (const node of [el, ...el.querySelectorAll('svg, i, span')]) {
      const cls = typeof node.className === 'string' ? node.className : (node.getAttribute && node.getAttribute('class')) || '';
      for (const tok of cls.split(/\s+/)) {
        const m = tok.match(ICON_PREFIX_RE);
        if (!m) continue;
        const sub = m[1].split(/[-_]+/).map(s => s.toLowerCase()).filter(s => s && !ICON_NOISE.has(s) && !/^\d+$/.test(s));
        if (sub.length) return { label: sub.join(' '), rawClass: tok, onSelf: node === el };
      }
    }
    return { label: '', rawClass: '', onSelf: false };
  }

  function extractStates(el, role) {
    const tag = el.tagName.toLowerCase();
    const itype = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    const states = {};
    if (el.hasAttribute('aria-expanded')) states.expanded = el.getAttribute('aria-expanded') === 'true';
    if (el.hasAttribute('aria-haspopup')) {
      const hp = clean(el.getAttribute('aria-haspopup')).toLowerCase();
      if (hp && hp !== 'false') states.haspopup = hp === 'true' ? true : hp;
    }
    const disabled = Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true';
    if (disabled) states.disabled = true;
    const readonly = Boolean(el.readOnly) || el.getAttribute('aria-readonly') === 'true';
    if (readonly) states.readonly = true;
    if (role === 'checkbox' || role === 'radio' || role === 'switch' || el.hasAttribute('aria-checked')) {
      if (el.indeterminate || el.getAttribute('aria-checked') === 'mixed') states.checked = 'mixed';
      else if (typeof el.checked === 'boolean' && tag === 'input') states.checked = Boolean(el.checked);
      else states.checked = el.getAttribute('aria-checked') === 'true';
    }
    if (el.hasAttribute('aria-selected')) states.selected = el.getAttribute('aria-selected') === 'true';
    if (Boolean(el.required) || el.getAttribute('aria-required') === 'true') states.required = true;
    const inv = clean(el.getAttribute('aria-invalid')).toLowerCase();
    if (inv && inv !== 'false') states.invalid = true;
    const editable = (!disabled && !readonly) && (tag === 'textarea' || tag === 'select' || (tag === 'input' && !NON_TEXT_INPUTS.has(itype)) || el.isContentEditable);
    if (editable) states.editable = true;
    if (tag === 'input' && !NON_TEXT_INPUTS.has(itype)) {
      const v = el.value || '';
      states.current_value = itype === 'password' ? (v.length > 0 ? '[REDACTED]' : '') : v.slice(0, 120);
    } else if (tag === 'textarea') {
      states.current_value = (el.value || '').slice(0, 120);
    } else if (tag === 'select') {
      const opt = el.selectedIndex >= 0 && el.options ? el.options[el.selectedIndex] : null;
      states.current_value = clean(opt ? (opt.text || opt.value) : el.value).slice(0, 120);
      const opts = [];
      for (const o of Array.from(el.options || [])) {
        if (o.hidden || (o.disabled && !o.selected)) continue;
        const lbl = clean(o.text || o.label || o.value);
        if (lbl && opts.length < 25) opts.push(lbl.slice(0, 80));
      }
      if (opts.length) states.options = opts;
    } else if (editable && ['textbox', 'searchbox', 'spinbutton', 'combobox'].includes(role)) {
      states.current_value = clean(el.textContent).slice(0, 120);
    }
    return states;
  }

  function extractScope(el) {
    const sc = el.closest('li, [role="listitem"], tr, [role="row"], article, [role="article"], fieldset, [role="group"], section[aria-label], [role="region"], dialog[open], [role="dialog"]');
    if (!sc || sc === el) return { role: '', text: '' };
    const t = sc.tagName.toLowerCase();
    const exp = clean(sc.getAttribute('role')).split(/\s+/)[0].toLowerCase();
    const role = (t === 'li' || exp === 'listitem') ? 'listitem'
      : (t === 'tr' || exp === 'row') ? 'row'
      : (t === 'article' || exp === 'article') ? 'article'
      : (t === 'fieldset' || exp === 'group') ? 'group'
      : (t === 'dialog' || exp === 'dialog') ? 'dialog'
      : (t === 'section' || exp === 'region') ? 'region' : '';
    if (!role) return { role: '', text: '' };
    let text = '';
    if (role === 'row') {
      for (const c of sc.querySelectorAll('td, th, [role="cell"], [role="gridcell"]')) {
        const ct = visText(c);
        if (ct && ct.length >= 2 && !/^\$?\d+(?:[.,]\d+)?$/.test(ct)) { text = ct.slice(0, 80); break; }
      }
    } else if (['article', 'region', 'dialog'].includes(role)) {
      const h = sc.querySelector('h1, h2, h3, h4, h5, h6, [role="heading"]');
      if (h) text = visText(h).slice(0, 80);
    }
    return { role, text: text || visText(sc).slice(0, 80) };
  }

  function computeDomPath(el) {
    const segs = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      if (cur === document.body) { segs.push('body'); break; }
      let idx = 1, sib = cur.previousElementSibling;
      while (sib) { if (sib.tagName === cur.tagName) idx++; sib = sib.previousElementSibling; }
      segs.push(`${cur.tagName.toLowerCase()}:${idx}`);
      cur = cur.parentElement;
    }
    return segs.reverse().join('>');
  }

  function stableCssFallback(el, tag, iconInfo, tipAttr, tipVal) {
    for (const ta of ['data-testid', 'data-test', 'data-cy', 'data-qa']) {
      const tv = clean(el.getAttribute(ta));
      if (tv) {
        const sel = `[${ta}=${JSON.stringify(tv)}]`;
        try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
      }
    }
    const elId = clean(el.getAttribute('id'));
    if (elId && !/\d{5,}/.test(elId)) {
      const sel = `#${CSS.escape(elId)}`;
      try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
    }
    if (tipAttr && tipVal) {
      const sel = `${tag}[${tipAttr}=${JSON.stringify(tipVal)}]`;
      try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
    }
    if (iconInfo.rawClass) {
      const sel = iconInfo.onSelf ? `${tag}.${CSS.escape(iconInfo.rawClass)}` : `${tag}:has(.${CSS.escape(iconInfo.rawClass)})`;
      try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
    }
    const nameAttr = clean(el.getAttribute('name'));
    if (nameAttr) {
      const sel = `${tag}[name=${JSON.stringify(nameAttr)}]`;
      try { if (document.querySelectorAll(sel).length === 1) return sel; } catch (_) {}
    }
    return '';
  }

  function probeNameHint(el, role, iconInfo) {
    const tag = el.tagName.toLowerCase();
    const aria = clean(el.getAttribute('aria-label'));
    if (aria) return { name: aria, source: 'aria', tipAttr: '', tipVal: '' };
    const lblBy = clean(el.getAttribute('aria-labelledby'));
    if (lblBy) {
      const joined = lblBy.split(/\s+/).map(id => document.getElementById(id)).filter(Boolean).map(n => clean(n.textContent)).filter(Boolean).join(' ');
      if (joined) return { name: joined, source: 'aria', tipAttr: '', tipVal: '' };
    }
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      if (el.labels && el.labels.length) {
        const ltxt = Array.from(el.labels).map(l => visText(l)).filter(Boolean).join(' ');
        if (ltxt) return { name: ltxt, source: 'label', tipAttr: '', tipVal: '' };
      }
      const itype = (el.getAttribute('type') || 'text').toLowerCase();
      if (['submit', 'button', 'reset'].includes(itype) && clean(el.value)) return { name: clean(el.value), source: 'text', tipAttr: '', tipVal: '' };
    } else {
      const vt = visText(el);
      if (vt) return { name: vt, source: 'text', tipAttr: '', tipVal: '' };
    }
    for (const ta of ['title', 'data-tooltip', 'data-original-title']) {
      const tv = clean(el.getAttribute(ta));
      if (tv) return { name: tv, source: 'tooltip', tipAttr: ta, tipVal: tv };
    }
    const svgT = el.querySelector('svg title');
    if (svgT && clean(svgT.textContent)) return { name: clean(svgT.textContent), source: 'svg_title', tipAttr: '', tipVal: '' };
    const svgA = el.querySelector('svg[aria-label]');
    if (svgA && clean(svgA.getAttribute('aria-label'))) return { name: clean(svgA.getAttribute('aria-label')), source: 'svg_title', tipAttr: '', tipVal: '' };
    const imgAlt = el.querySelector('img[alt]');
    if (imgAlt && clean(imgAlt.getAttribute('alt'))) return { name: clean(imgAlt.getAttribute('alt')), source: 'aria', tipAttr: '', tipVal: '' };
    if (iconInfo.label) return { name: iconInfo.label, source: 'icon_class', tipAttr: '', tipVal: '' };
    if (tag === 'input' || tag === 'textarea') {
      const ph = clean(el.getAttribute('placeholder'));
      if (ph) return { name: ph, source: 'placeholder', tipAttr: '', tipVal: '' };
    }
    const na = clean(el.getAttribute('name'));
    if (na) return { name: na, source: 'attr', tipAttr: '', tipVal: '' };
    if (tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'password') return { name: 'password', source: 'attr', tipAttr: '', tipVal: '' };
    return { name: '', source: 'none', tipAttr: '', tipVal: '' };
  }

  let hiddenCount = 0, occludedCount = 0, offscreenCount = 0;
  const namedLinkHrefs = [];
  const meta = [];

  for (const el of Array.from(document.querySelectorAll(PROBE_SELECTOR))) {
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'hidden') continue;
    if (isHidden(el)) { hiddenCount++; continue; }
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) { hiddenCount++; continue; }
    const vis = classifyVis(el, rect);
    if (vis.status === 'hidden') { hiddenCount++; continue; }
    if (vis.status === 'occluded') { occludedCount++; continue; }
    if (vis.status === 'offscreen') offscreenCount++;

    const role = resolveRole(el);
    // Skip table cells whose sole visible content is already captured as interactive child controls
    if (role === 'cell' || role === 'columnheader') {
      const vt = visText(el);
      if (!vt || vt.length > 160) continue;
      const kids = Array.from(el.querySelectorAll('a, button, input, select, textarea, [role="button"], [role="link"]')).filter(k => !isHidden(k));
      if (kids.length > 0) {
        const kidTxt = clean(kids.map(k => visText(k)).filter(Boolean).join(' '));
        if (kidTxt && kidTxt.toLowerCase() === vt.toLowerCase()) continue;
      }
    }
    const zone = resolveZone(el);
    const iconInfo = extractIcon(el);
    const nInfo = probeNameHint(el, role, iconInfo);
    const href = tag === 'a' ? clean(el.getAttribute('href')) : '';
    if (role === 'link' && href && nInfo.name && nInfo.source !== 'none') namedLinkHrefs.push(href);

    const states = extractStates(el, role);
    const scope = extractScope(el);
    if ((role === 'checkbox' || role === 'radio') && (!nInfo.name || nInfo.source === 'attr' || nInfo.source === 'none')) {
      let sib = el.nextSibling, inlineLbl = '';
      while (sib) {
        if (sib.nodeType === 3 && clean(sib.nodeValue)) { inlineLbl = clean(sib.nodeValue).slice(0, 80); break; }
        if (sib.nodeType === 1) {
          if (['input', 'br', 'select', 'textarea', 'button'].includes(sib.tagName.toLowerCase())) break;
          const t = visText(sib);
          if (t) { inlineLbl = t.slice(0, 80); break; }
        }
        sib = sib.nextSibling;
      }
      if (inlineLbl) states.context = inlineLbl;
      else if (scope.text) states.context = scope.text;
    } else if (role === 'spinbutton' && (!nInfo.name || nInfo.source === 'attr' || nInfo.source === 'none') && scope.text) {
      states.context = scope.text;
    }

    let testId = '', testIdAttr = '';
    for (const ta of ['data-testid', 'data-test', 'data-cy', 'data-qa']) {
      const tv = clean(el.getAttribute(ta));
      if (tv) { testId = tv; testIdAttr = ta; break; }
    }
    const cssFb = stableCssFallback(el, tag, iconInfo, nInfo.tipAttr, nInfo.tipVal);
    meta.push({
      role, tag, zone,
      name: nInfo.name,
      name_source: nInfo.source,
      bbox: [Math.round(rect.left), Math.round(rect.top), Math.round(rect.width), Math.round(rect.height)],
      offscreen: vis.offscreen,
      states,
      test_id: testId,
      test_id_attr: testIdAttr,
      tooltip_attr: nInfo.tipAttr,
      tooltip_val: nInfo.tipVal,
      css_fallback: cssFb,
      dom_path: computeDomPath(el),
      href,
      container_role: scope.role,
      container_text: scope.text,
      id_attr: clean(el.getAttribute('id')),
    });
  }

  return {
    url: window.location.href,
    title: document.title || '',
    viewport: [vw, vh],
    excluded_hidden_count: hiddenCount,
    excluded_occluded_count: occludedCount,
    offscreen_count: offscreenCount,
    scroll_y: Math.round(window.scrollY || window.pageYOffset || 0),
    scroll_height: Math.round(Math.max(document.documentElement?.scrollHeight || 0, document.body?.scrollHeight || 0, vh)),
    viewport_height: vh,
    has_open_modal: hasOpenModal,
    named_link_hrefs: Array.from(new Set(namedLinkHrefs)),
    elements: meta,
  };
}
"""


_ARIA_INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "link",
        "button",
        "textbox",
        "searchbox",
        "combobox",
        "listbox",
        "checkbox",
        "radio",
        "switch",
        "spinbutton",
        "tab",
        "menuitem",
        "heading",
        "cell",
        "gridcell",
        "rowheader",
        "columnheader",
        "alert",
        "status",
    }
)
_CELL_ROLE_FAMILY: frozenset[str] = frozenset({"cell", "gridcell", "rowheader", "columnheader"})
_ARIA_NODE_LINE_RE = re.compile(
    r'^(\s*)-\s+([a-zA-Z][a-zA-Z0-9_-]*)(?:\s+"((?:[^"\\]|\\.)*)")?((?:\s+\[[^\]]+\])*)\s*(?::\s*(.*))?$'
)
_ARIA_TEXT_ROLES: frozenset[str] = frozenset(
    {"text", "strong", "emphasis", "paragraph", "generic", "status", "alert", "listitem", "term", "definition", "blockquote"}
)
_ARIA_LANDMARK_ROLES: frozenset[str] = frozenset(
    {"dialog", "alertdialog", "banner", "navigation", "complementary", "contentinfo", "main"}
)
_ARIA_CONTAINER_ROLES: frozenset[str] = frozenset({"row", "listitem", "article", "group", "dialog", "region"})


def _unquote_aria_val(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        try:
            return str(json.loads(s))
        except Exception:
            return s[1:-1]
    return s


def _build_locator_hint_and_key(
    role: str,
    name: str,
    name_source: NameSource,
    zone: ScreenZone,
    test_id: str,
    test_id_attr: str,
    tooltip_attr: str,
    tooltip_val: str,
    css_fallback: str,
    id_attr: str,
) -> tuple[str, str]:
    stable_id = id_attr if (id_attr and not re.search(r"\d{5,}", id_attr)) else ""
    if test_id and (test_id_attr or "data-testid") == "data-testid":
        return f"testid={json.dumps(test_id, ensure_ascii=False)}", f"{zone}|testid:{test_id}"
    if name_source == "label" and name:
        return f"label={json.dumps(name, ensure_ascii=False)}", f"{zone}|label:{role}:{name}"
    if name_source == "placeholder" and name:
        return f"placeholder={json.dumps(name, ensure_ascii=False)}", f"{zone}|placeholder:{role}:{name}"
    if name_source == "tooltip" and tooltip_attr == "title" and tooltip_val:
        bk = f"{zone}|id:{stable_id}" if stable_id else f"{zone}|title:{role}:{tooltip_val}"
        return f"title={json.dumps(tooltip_val, ensure_ascii=False)}", bk
    if name_source in ("icon_class", "tooltip", "attr"):
        hint = f"css={css_fallback}" if css_fallback else (f"css=#{stable_id}" if stable_id else f"role={role}")
        bk = f"{zone}|id:{stable_id}" if stable_id else f"{zone}|css:{css_fallback or (role + ':' + name)}"
        return hint, bk
    if role == "text" and name:
        bk = f"{zone}|id:{stable_id}" if stable_id else f"{zone}|text:{name}"
        return f"text={json.dumps(name, ensure_ascii=False)}", bk
    if name and name_source in ("aria", "text", "svg_title"):
        bk = f"{zone}|id:{stable_id}" if stable_id else f"{zone}|role:{role}:{name}"
        return f"role={role}[name={json.dumps(name, ensure_ascii=False)}]", bk
    if css_fallback:
        bk = f"{zone}|id:{stable_id}" if stable_id else f"{zone}|css:{css_fallback}"
        return f"css={css_fallback}", bk
    return f"role={role}", f"{zone}|role:{role}"


def _parse_aria_snapshot(
    aria_yaml: str,
) -> tuple[list[dict[str, Any]], list[tuple[ScreenZone, str, str]]]:
    """Parse Playwright's native Chromium `aria_snapshot()` into interactive/semantic nodes AND text nodes."""
    if not aria_yaml:
        return [], []

    interactive_nodes: list[dict[str, Any]] = []
    text_nodes: list[tuple[ScreenZone, str, str]] = []
    zone_stack: list[tuple[int, ScreenZone]] = [(-1, "main")]
    container_stack: list[tuple[int, str, str]] = []
    skip_text_until_indent: int | None = None
    pending_unnamed_cell: tuple[int, dict[str, Any]] | None = None
    inline_run: list[tuple[int, ScreenZone, str]] = []

    def _flush_inline() -> None:
        nonlocal inline_run
        if len(inline_run) >= 2:
            joined = re.sub(r"\s+", " ", " ".join(t for _, _, t in inline_run)).strip()
            if 2 <= len(joined) <= 160:
                text_nodes.append((inline_run[0][1], "text", joined))
        inline_run = []

    for raw_line in aria_yaml.splitlines():
        if not raw_line.strip():
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        m = _ARIA_NODE_LINE_RE.match(raw_line)
        if not m:
            _flush_inline()
            continue

        if skip_text_until_indent is not None and indent <= skip_text_until_indent:
            skip_text_until_indent = None
        if pending_unnamed_cell is not None and indent <= pending_unnamed_cell[0]:
            pending_unnamed_cell = None
        while len(zone_stack) > 1 and indent <= zone_stack[-1][0]:
            zone_stack.pop()
        while container_stack and indent <= container_stack[-1][0]:
            container_stack.pop()

        role = m.group(2).lower()
        quoted_name = m.group(3)
        attrs_raw = m.group(4) or ""
        trailing_val = (m.group(5) or "").strip()

        if quoted_name is not None:
            try:
                name = str(json.loads(f'"{quoted_name}"'))
            except Exception:
                name = quoted_name
        else:
            name = ""
        name = re.sub(r"\s+", " ", name).strip()

        cur_zone = zone_stack[-1][1]

        # Stitch nested text/paragraph inside an unnamed `- cell:` / `- gridcell:` block
        if pending_unnamed_cell is not None and indent > pending_unnamed_cell[0]:
            if role in ("text", "strong", "emphasis", "paragraph", "generic") and trailing_val and not trailing_val.startswith("/"):
                child_txt = re.sub(r"\s+", " ", _unquote_aria_val(trailing_val)).strip()
                if child_txt:
                    prev_nm = pending_unnamed_cell[1]["name"]
                    pending_unnamed_cell[1]["name"] = f"{prev_nm} {child_txt}".strip()[:140]
                    continue

        if role in _ARIA_LANDMARK_ROLES:
            _flush_inline()
            z: ScreenZone = (
                "modal"
                if role in ("dialog", "alertdialog")
                else ("header" if role == "banner" else ("sidebar" if role == "complementary" else ("footer" if role == "contentinfo" else "main")))
            )
            zone_stack.append((indent, z))
            if role in ("dialog", "alertdialog"):
                container_stack.append((indent, "dialog", name[:80]))
            if trailing_val and not trailing_val.startswith("/"):
                inline_val = re.sub(r"\s+", " ", _unquote_aria_val(trailing_val)).strip()
                if 2 <= len(inline_val) <= 160:
                    text_nodes.append((z, "text", inline_val))
            continue

        if role in _ARIA_CONTAINER_ROLES:
            c_txt = name[:80] if name else re.sub(r"\s+", " ", _unquote_aria_val(trailing_val)).strip()[:80]
            container_stack.append((indent, role, c_txt))

        if role in _ARIA_INTERACTIVE_ROLES:
            _flush_inline()
            if not name and trailing_val and not trailing_val.startswith("/"):
                name = re.sub(r"\s+", " ", _unquote_aria_val(trailing_val)).strip()
            aria_states: dict[str, Any] = {}
            if "[disabled]" in attrs_raw:
                aria_states["disabled"] = True
            if "[checked]" in attrs_raw:
                aria_states["checked"] = True
            elif "[checked=mixed]" in attrs_raw:
                aria_states["checked"] = "mixed"
            if "[expanded]" in attrs_raw:
                aria_states["expanded"] = True
            if "[selected]" in attrs_raw:
                aria_states["selected"] = True
            c_role, c_text = (container_stack[-1][1], container_stack[-1][2]) if container_stack else ("", "")
            node_dict = {
                "role": role,
                "name": name[:140],
                "zone": cur_zone,
                "aria_states": aria_states,
                "container_role": c_role,
                "container_text": c_text,
            }
            interactive_nodes.append(node_dict)
            if role in _CELL_ROLE_FAMILY and not node_dict["name"]:
                pending_unnamed_cell = (indent, node_dict)
            skip_text_until_indent = indent
            continue

        if skip_text_until_indent is not None and indent > skip_text_until_indent:
            continue

        if role in _ARIA_TEXT_ROLES and trailing_val:
            val = re.sub(r"\s+", " ", _unquote_aria_val(trailing_val)).strip()
            if not val or val.startswith("/") or len(val) < 2 or len(val) > 160:
                _flush_inline()
                continue
            t_role = "alert" if role == "alert" else ("status" if role == "status" else "text")
            if role in ("text", "strong", "emphasis"):
                if inline_run and inline_run[-1][0] == indent and inline_run[-1][1] == cur_zone:
                    inline_run.append((indent, cur_zone, val))
                else:
                    _flush_inline()
                    inline_run = [(indent, cur_zone, val)]
            else:
                _flush_inline()
            text_nodes.append((cur_zone, t_role, val))
        else:
            _flush_inline()

    _flush_inline()
    return interactive_nodes, text_nodes


def _build_elements_from_aria_and_probe(
    raw_aria: str,
    probe: dict[str, Any],
    *,
    max_text_nodes: int = 80,
) -> list[XRayElement]:
    """Build XRayElements with Chromium's native `aria_snapshot()` as PRIMARY source, enriched by live DOM probe."""
    probe_items: list[dict[str, Any]] = list(probe.get("elements") or [])
    has_modal = bool(probe.get("has_open_modal")) or any(p.get("zone") == "modal" for p in probe_items)
    named_link_hrefs: set[str] = set(probe.get("named_link_hrefs") or [])
    used_probe_indices: set[int] = set()

    def _roles_compatible(aria_role: str, probe_role: str) -> bool:
        if aria_role == probe_role:
            return True
        return aria_role in _CELL_ROLE_FAMILY and probe_role in _CELL_ROLE_FAMILY

    def _match_probe(role: str, name: str, zone: ScreenZone) -> dict[str, Any] | None:
        norm_name = (name or "").strip().lower()
        # Pass 1: exact (role, name) match
        if norm_name:
            for idx, p in enumerate(probe_items):
                if idx in used_probe_indices:
                    continue
                if _roles_compatible(role, str(p.get("role") or "")) and (p.get("name") or "").strip().lower() == norm_name:
                    used_probe_indices.add(idx)
                    return p
        # Pass 2: exact role + zone match ONLY for genuinely unnamed probe controls (never steal a named probe link/button!)
        if not norm_name:
            for idx, p in enumerate(probe_items):
                if idx in used_probe_indices:
                    continue
                p_has_accessible_name = bool((p.get("name") or "").strip()) and p.get("name_source") in (
                    "text",
                    "aria",
                    "label",
                    "svg_title",
                )
                if p_has_accessible_name:
                    continue
                if _roles_compatible(role, str(p.get("role") or "")) and (p.get("zone") == zone or zone == "main"):
                    used_probe_indices.add(idx)
                    return p
        # Pass 3: substring match on same role (e.g. ARIA name includes nested badge or whitespace diff)
        if norm_name:
            for idx, p in enumerate(probe_items):
                if idx in used_probe_indices:
                    continue
                pname = (p.get("name") or "").strip().lower()
                if _roles_compatible(role, str(p.get("role") or "")) and pname and (norm_name in pname or pname in norm_name):
                    used_probe_indices.add(idx)
                    return p
        return None

    aria_interactive, aria_texts = _parse_aria_snapshot(raw_aria)
    elements: list[XRayElement] = []
    key_counts: dict[str, int] = {}

    def _alloc_stable_key(base_key: str) -> str:
        cnt = key_counts.get(base_key, 0) + 1
        key_counts[base_key] = cnt
        return base_key if cnt == 1 else f"{base_key}#{cnt}"

    # 1. Primary pass: Native Chromium ARIA interactive/semantic nodes
    for anode in aria_interactive:
        role = anode["role"]
        aria_name = anode["name"]
        zone: ScreenZone = anode["zone"]
        matched = _match_probe(role, aria_name, zone)

        # Skip unnamed wrapper links (no accessible name) — prevents brittle positional CSS on image wrappers
        if role == "link" and not aria_name:
            if matched is None:
                continue
            href = str(matched.get("href") or "")
            if (href and href in named_link_hrefs) or (not matched.get("test_id") and not matched.get("tooltip_val")):
                continue

        # If the live hit-testing probe ran and excluded this element (hidden or backdrop-occluded), respect hit-testing —
        # EXCEPT preserve named non-empty ARIA table data cells (`cell`/`gridcell`/`rowheader`/`columnheader`) when no modal is open
        # (unless the cell's text is purely interactive child controls, e.g. Edit/Delete buttons already captured in probe_items).
        if matched is None and probe_items:
            if not (role in _CELL_ROLE_FAMILY and aria_name and not has_modal):
                continue
            low_cname = aria_name.lower()
            if any(
                p.get("role") in ("button", "link")
                and (p.get("name") or "").strip()
                and (p.get("name") or "").strip().lower() in low_cname.split()
                for p in probe_items
            ):
                continue

        if role in _CELL_ROLE_FAMILY and matched and matched.get("role") == "columnheader":
            role = "columnheader"
        eff_zone: ScreenZone = matched["zone"] if matched else zone
        eff_name = aria_name or (str(matched.get("name") or "") if matched else "")
        if aria_name:
            if role in ("alert", "status", "heading", "cell", "columnheader", "text") and (
                not matched or matched.get("name_source") == "text"
            ):
                eff_source = "text"
            elif matched and matched.get("name_source") == "label":
                eff_source = "label"
            else:
                eff_source = "aria"
        elif matched:
            eff_source = matched.get("name_source") or "none"
        else:
            eff_source = "none"

        merged_states: dict[str, Any] = dict(anode.get("aria_states") or {})
        if matched and matched.get("states"):
            merged_states.update(matched["states"])
        bbox_raw = matched.get("bbox") if matched else [0, 0, 0, 0]
        test_id = str(matched.get("test_id") or "") if matched else ""
        test_id_attr = str(matched.get("test_id_attr") or "") if matched else ""
        tip_attr = str(matched.get("tooltip_attr") or "") if matched else ""
        tip_val = str(matched.get("tooltip_val") or "") if matched else ""
        css_fb = str(matched.get("css_fallback") or "") if matched else ""
        id_attr = str(matched.get("id_attr") or "") if matched else ""
        c_role = (str(matched.get("container_role") or "") if matched else "") or anode.get("container_role") or ""
        c_text = (str(matched.get("container_text") or "") if matched else "") or anode.get("container_text") or ""

        loc_hint, base_key = _build_locator_hint_and_key(
            role, eff_name, eff_source, eff_zone, test_id, test_id_attr, tip_attr, tip_val, css_fb, id_attr
        )
        elements.append(
            XRayElement(
                node_id=f"x{len(elements) + 1}",
                role=role,
                name=eff_name,
                tag=str(matched.get("tag") or role) if matched else role,
                zone=eff_zone,
                bbox=(int(bbox_raw[0]), int(bbox_raw[1]), int(bbox_raw[2]), int(bbox_raw[3])),
                states=merged_states,
                stable_key=_alloc_stable_key(base_key),
                locator_hint=loc_hint,
                dom_path=str(matched.get("dom_path") or "") if matched else "",
                name_source=eff_source,
                css_fallback=css_fb,
                test_id=test_id,
                test_id_attr=test_id_attr,
                tooltip_attr=tip_attr,
                tooltip_val=tip_val,
                offscreen=matched.get("offscreen") if matched else None,
                container_role=c_role,
                container_text=c_text,
            )
        )

    # 2. Secondary pass: Genuinely nameless/special live controls from probe (icon buttons, opacity:0 checkables, fallback if aria_snapshot empty)
    for idx, p in enumerate(probe_items):
        if idx in used_probe_indices:
            continue
        role = str(p.get("role") or "")
        name = str(p.get("name") or "")
        src: NameSource = p.get("name_source") or "none"
        href = str(p.get("href") or "")
        if role == "link" and (not name or src == "none"):
            if (href and href in named_link_hrefs) or (not p.get("test_id") and not p.get("tooltip_val")):
                continue
        zone = p["zone"]
        bbox_raw = p.get("bbox") or [0, 0, 0, 0]
        test_id = str(p.get("test_id") or "")
        test_id_attr = str(p.get("test_id_attr") or "")
        tip_attr = str(p.get("tooltip_attr") or "")
        tip_val = str(p.get("tooltip_val") or "")
        css_fb = str(p.get("css_fallback") or "")
        id_attr = str(p.get("id_attr") or "")
        loc_hint, base_key = _build_locator_hint_and_key(
            role, name, src, zone, test_id, test_id_attr, tip_attr, tip_val, css_fb, id_attr
        )
        elements.append(
            XRayElement(
                node_id=f"x{len(elements) + 1}",
                role=role,
                name=name,
                tag=str(p.get("tag") or role),
                zone=zone,
                bbox=(int(bbox_raw[0]), int(bbox_raw[1]), int(bbox_raw[2]), int(bbox_raw[3])),
                states=dict(p.get("states") or {}),
                stable_key=_alloc_stable_key(base_key),
                locator_hint=loc_hint,
                dom_path=str(p.get("dom_path") or ""),
                name_source=src,
                css_fallback=css_fb,
                test_id=test_id,
                test_id_attr=test_id_attr,
                tooltip_attr=tip_attr,
                tooltip_val=tip_val,
                offscreen=p.get("offscreen") or None,
                container_role=str(p.get("container_role") or ""),
                container_text=str(p.get("container_text") or ""),
            )
        )

    # 3. Visible text nodes from native ARIA tree (deduplicated against existing names)
    seen_lower: set[str] = {el.name.strip().lower() for el in elements if (el.name or "").strip()}
    text_added = 0
    for z, t_role, txt in aria_texts:
        if has_modal and z != "modal":
            continue
        low = txt.lower()
        if low in seen_lower:
            continue
        seen_lower.add(low)
        elements.append(
            XRayElement(
                node_id=f"x{len(elements) + 1}",
                role=t_role,
                name=txt,
                tag="text",
                zone=z,
                bbox=(0, 0, 0, 0),
                states={},
                stable_key=_alloc_stable_key(f"{z}|text:{txt}"),
                locator_hint=f"text={json.dumps(txt, ensure_ascii=False)}",
                dom_path="",
                name_source="text",
                css_fallback="",
            )
        )
        text_added += 1
        if text_added >= max_text_nodes:
            break

    return elements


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
    """Capture a Playwright-native `aria_snapshot()` (PRIMARY) + thin live metadata probe XRaySnapshot."""
    raw_aria = ""
    try:
        raw_aria = await page.locator("body").aria_snapshot()
    except Exception:
        raw_aria = ""
    probe = await page.evaluate(_XRAY_METADATA_PROBE_JS)
    elements = _build_elements_from_aria_and_probe(raw_aria, probe)
    vp = probe.get("viewport") or [1280, 720]
    return XRaySnapshot(
        url=str(probe.get("url") or ""),
        title=str(probe.get("title") or ""),
        viewport=(int(vp[0]), int(vp[1])),
        elements=elements,
        excluded_hidden_count=int(probe.get("excluded_hidden_count") or 0),
        excluded_occluded_count=int(probe.get("excluded_occluded_count") or 0),
        offscreen_count=int(probe.get("offscreen_count") or 0),
        scroll_y=int(probe.get("scroll_y") or 0),
        scroll_height=int(probe.get("scroll_height") or int(vp[1])),
        viewport_height=int(probe.get("viewport_height") or int(vp[1])),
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
    match_sel = element.css_fallback
    if not match_sel and element.dom_path:
        match_sel = " > ".join(
            "body" if seg == "body" else (f"{seg.split(':')[0]}:nth-of-type({seg.split(':')[1]})" if ":" in seg else seg)
            for seg in element.dom_path.split(">")
        )
    if match_sel and scoped_group_candidates:
        for g_loc, g_spec in scoped_group_candidates:
            try:
                cnt = await g_loc.count()
                if cnt > 1:
                    matched_idx = await g_loc.evaluate_all(
                        "(els, sel) => { const t = document.querySelector(sel); return t ? els.indexOf(t) : -1; }",
                        match_sel,
                    )
                    if isinstance(matched_idx, int) and 0 <= matched_idx < cnt:
                        nth_loc = g_loc.nth(matched_idx)
                        if await nth_loc.count() == 1:
                            return nth_loc, f"{g_spec}>>nth={matched_idx}"
            except Exception:
                continue

    # Priority 5c: Duplicate ARIA role+name disambiguation via live DOM occurrence index `.nth(idx)`
    if match_sel and element.role != "text" and element.name and element.name_source in _ARIA_ACCESSIBLE_NAME_SOURCES:
        role_loc = page.get_by_role(element.role, name=element.name, exact=True)
        try:
            cnt = await role_loc.count()
            if cnt > 1:
                matched_idx = await role_loc.evaluate_all(
                    "(els, sel) => { const t = document.querySelector(sel); return t ? els.indexOf(t) : -1; }",
                    match_sel,
                )
                if isinstance(matched_idx, int) and 0 <= matched_idx < cnt:
                    nth_loc = role_loc.nth(matched_idx)
                    if await nth_loc.count() == 1:
                        return nth_loc, f'role={element.role}[name="{element.name}"]>>nth={matched_idx}'
        except Exception:
            pass

    # Priority 6: Last-resort CSS fallback (only if ALL semantic locators Priorities 1-5c failed)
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

    def __init__(
        self,
        page: Any | None = None,
        *,
        ignore_static_assets: bool = True,
        target_url: str = "",
    ) -> None:
        self._page: Any | None = None
        self._ignore_static_assets = ignore_static_assets
        self._target_url = (target_url or "").strip()
        self._in_flight: set[Any] = set()
        self._req_start_ts: dict[Any, float] = {}
        self._last_activity_ts: float = time.monotonic()

        self._responses: list[NetworkResponseEvent] = []
        self._failed_requests: list[NetworkFailureEvent] = []
        self._console_errors: list[str] = []
        self._page_errors: list[str] = []
        self._page_error_events: list[PageErrorEvent] = []
        self._dialogs: list[DialogEvent] = []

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
        page.on("dialog", self._on_dialog)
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
            ("dialog", self._on_dialog),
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
        raw_msg = str(getattr(exc, "message", "") or "").strip()
        raw_stack = str(getattr(exc, "stack", "") or "").strip()
        txt = raw_msg or str(exc).strip()
        if txt:
            first_line = txt.splitlines()[0].strip()[:300]
            self._page_errors.append(first_line)
            full_stack = raw_stack or str(exc).strip()
            script_url = extract_script_url_from_stack(full_stack)
            page_url = self._target_url or str(getattr(self._page, "url", "") or "")
            is_fp = is_same_registrable_origin(script_url, page_url)
            self._page_error_events.append(
                PageErrorEvent(
                    message=first_line,
                    stack=full_stack[:1200],
                    script_url=script_url,
                    is_first_party=is_fp,
                )
            )

    def _on_dialog(self, dialog: Any) -> None:
        dtype = str(getattr(dialog, "type", "alert") or "alert")
        if callable(getattr(dialog, "type", None)):
            dtype = str(dialog.type() or "alert")
        msg = str(getattr(dialog, "message", "") or "")
        if callable(getattr(dialog, "message", None)):
            msg = str(dialog.message() or "")
        self._dialogs.append(DialogEvent(dialog_type=dtype.lower(), message=msg.strip()[:240]))
        self._last_activity_ts = time.monotonic()
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(dialog.accept())
        except Exception:
            pass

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
        """Return and clear all network/console/page/dialog events accumulated since the previous drain."""
        step = StepTelemetry(
            responses=list(self._responses),
            failed_requests=list(self._failed_requests),
            console_errors=list(self._console_errors),
            page_errors=list(self._page_errors),
            page_error_events=list(self._page_error_events),
            dialogs=list(self._dialogs),
        )
        self._responses.clear()
        self._failed_requests.clear()
        self._console_errors.clear()
        self._page_errors.clear()
        self._page_error_events.clear()
        self._dialogs.clear()
        return step


async def diagnose_zero_delta_click(
    page: Any,
    element: XRayElement | None,
    telemetry: StepTelemetry | None = None,
) -> str:
    """Inspect native HTML5 `:invalid` form validation, hit-point occlusion, and JS dialogs after a same-URL/zero-delta click."""
    bbox = list(element.bbox) if (element is not None and element.bbox[2] >= 2 and element.bbox[3] >= 2) else None
    probe_js = """(bbox) => {
      const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
      const invalids = Array.from(document.querySelectorAll('input:invalid, select:invalid, textarea:invalid'))
        .filter((el) => {
          const st = window.getComputedStyle(el);
          return !el.hidden && st.display !== 'none' && st.visibility !== 'hidden';
        })
        .slice(0, 4)
        .map((el) => {
          const lbl = (el.labels && el.labels.length)
            ? clean(Array.from(el.labels).map((l) => l.textContent).join(' '))
            : clean(el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name') || el.id || el.tagName);
          return `${lbl}: "${clean(el.validationMessage || 'invalid')}"`;
        });
      let hitDesc = '';
      if (Array.isArray(bbox) && bbox.length === 4) {
        const cx = Math.max(0, Math.min((window.innerWidth || 1280) - 1, bbox[0] + bbox[2] * 0.5));
        const cy = Math.max(0, Math.min((window.innerHeight || 720) - 1, bbox[1] + bbox[3] * 0.5));
        const hit = document.elementFromPoint(cx, cy);
        if (hit) {
          const htag = hit.tagName ? hit.tagName.toLowerCase() : '';
          const hrole = clean(hit.getAttribute && hit.getAttribute('role'));
          const hcls = typeof hit.className === 'string' ? clean(hit.className).slice(0, 50) : '';
          hitDesc = `${htag}${hrole ? '[role=' + hrole + ']' : ''}${hit.id ? '#' + hit.id : ''}${hcls ? '.' + hcls.split(' ')[0] : ''}`;
        }
      }
      return { url: window.location.href, invalids, hitDesc };
    }"""
    parts: list[str] = []
    if telemetry and telemetry.dialogs:
        d_str = "; ".join(f'{d.dialog_type}("{d.message}") [accepted]' for d in telemetry.dialogs)
        parts.append(f"JS dialog handled: {d_str}")
    try:
        res = await page.evaluate(probe_js, bbox)
        invalids = res.get("invalids") or []
        if invalids:
            parts.append(
                "HTML5 form validation blocked submit on invalid/empty field(s): ["
                + "; ".join(str(x) for x in invalids)
                + "] — fill the required field cleanly (and press Escape/Tab if a popup/datepicker cleared or obscured it) before clicking submit."
            )
        hit_desc = str(res.get("hitDesc") or "")
        if hit_desc and element is not None and element.tag and not hit_desc.startswith(element.tag.lower()):
            parts.append(f"Click target center currently hits `{hit_desc}` at url={res.get('url', '')}.")
        elif not parts:
            parts.append(f"Click produced zero DOM/URL delta at url={res.get('url', '')}.")
    except Exception:
        if not parts:
            parts.append("Click produced zero DOM/URL delta.")
    return " ".join(parts)


async def diagnose_click_interception(
    page: Any,
    element: XRayElement | None,
) -> dict[str, Any]:
    """Inspect `document.activeElement` and floating popover/datepicker/menu overlays covering `element`."""
    bbox = list(element.bbox) if (element is not None and element.bbox[2] >= 2 and element.bbox[3] >= 2) else None
    probe_js = """(bbox) => {
      const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
      const ae = document.activeElement;
      const activeDesc = ae && ae !== document.body
        ? `${ae.tagName.toLowerCase()}${ae.id ? '#' + ae.id : ''}${ae.getAttribute('name') ? '[name=' + ae.getAttribute('name') + ']' : ''}`
        : '';
      const vw = window.innerWidth || 1280;
      const vh = window.innerHeight || 720;
      const overlays = [];
      for (const el of Array.from(document.querySelectorAll('[role="dialog"], [role="listbox"], [role="grid"], [role="menu"], table, div'))) {
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) continue;
        const pos = st.position;
        const isRoleOverlay = ['dialog', 'listbox', 'grid', 'menu'].includes((el.getAttribute('role') || '').toLowerCase());
        const isFloating = (pos === 'fixed' || pos === 'absolute') && (parseInt(st.zIndex, 10) > 0 || el.tagName.toLowerCase() === 'table' || Boolean(el.querySelector('table')));
        if (!isRoleOverlay && !isFloating) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 40 || r.height < 40 || r.right <= 0 || r.left >= vw || r.bottom <= 0 || r.top >= vh) continue;
        let coversTarget = false;
        if (Array.isArray(bbox) && bbox.length === 4) {
          const cx = bbox[0] + bbox[2] * 0.5;
          const cy = bbox[1] + bbox[3] * 0.5;
          coversTarget = cx >= r.left && cx <= r.right && cy >= r.top && cy <= r.bottom;
        }
        if (coversTarget || isRoleOverlay) {
          const cls = typeof el.className === 'string' ? clean(el.className).split(' ')[0] : '';
          overlays.push(`${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}${cls ? '.' + cls : ''}${coversTarget ? ' (covers target)' : ''}`);
          if (overlays.length >= 3) break;
        }
      }
      return { activeElement: activeDesc, overlays };
    }"""
    try:
        res = await page.evaluate(probe_js, bbox)
        if isinstance(res, dict):
            return {
                "active_element": str(res.get("activeElement") or ""),
                "overlays": list(res.get("overlays") or []),
            }
    except Exception:
        pass
    return {"active_element": "", "overlays": []}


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
    dialog_fired = bool(telemetry and telemetry.dialogs)
    has_meaningful_delta = bool(
        url_changed is not None
        or added
        or removed
        or changed
        or non_get_fired
        or dialog_fired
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
        or telemetry.dialogs
    ):
        lines.append("[TELEMETRY]")
        if telemetry.dialogs:
            dlg_items = [f'{d.dialog_type}("{d.message}") [accepted]' for d in telemetry.dialogs]
            lines.append("  DIALOG: " + " | ".join(dlg_items))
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

    _INTERACTIVE_DISPLAY_ROLES: frozenset[str] = frozenset(
        {"button", "link", "textbox", "searchbox", "combobox", "listbox", "checkbox", "radio", "switch", "spinbutton", "tab", "menuitem"}
    )
    interactive_by_zone: dict[ScreenZone, list[XRayElement]] = {z: [] for z in _ZONE_DISPLAY_ORDER}
    content_by_zone: dict[ScreenZone, list[XRayElement]] = {z: [] for z in _ZONE_DISPLAY_ORDER}
    for el in selected_elements:
        if el.role in _INTERACTIVE_DISPLAY_ROLES:
            interactive_by_zone.setdefault(el.zone, []).append(el)
        else:
            content_by_zone.setdefault(el.zone, []).append(el)

    lines.append("[ZONES]")
    lines.append("  INTERACTIVE CONTROLS (use for click/fill/select):")
    has_any_interactive = False
    for zone in _ZONE_DISPLAY_ORDER:
        z_items = interactive_by_zone.get(zone) or []
        if not z_items:
            continue
        has_any_interactive = True
        lines.append(f"  [{zone.upper()}]")
        for el in z_items:
            x, y, w, h = el.bbox
            state_str = _format_states(el.states, offscreen=el.offscreen)
            lines.append(
                f'    {el.node_id} [{el.role}] "{el.name}"{state_str} '
                f"[{x},{y},{w},{h}] {el.locator_hint}"
            )
    if not has_any_interactive:
        lines.append("    (none)")

    lines.append("  VISIBLE TEXT & CONTENT (read-only evidence — do NOT click unless no interactive link/button exists):")
    for zone in _ZONE_DISPLAY_ORDER:
        z_items = content_by_zone.get(zone) or []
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
