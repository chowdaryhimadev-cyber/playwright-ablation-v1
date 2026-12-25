"""Deterministic text-first browser X-Ray observer (hit-tested DOM, states/icons, network/console settle, mutation diff)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

ScreenZone = Literal["modal", "header", "sidebar", "footer", "main"]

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


@dataclass(frozen=True)
class XRaySnapshot:
    """Point-in-time visible viewport snapshot with excluded occluded/hidden element counts."""

    url: str
    title: str
    viewport: tuple[int, int]
    elements: list[XRayElement] = field(default_factory=list)
    excluded_hidden_count: int = 0
    excluded_occluded_count: int = 0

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
    'h1', 'h2', 'h3'
  ].join(', ');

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

  function isHiddenInAncestry(el) {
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
      if (parseFloat(st.opacity) === 0) return true;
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
    return false;
  }

  function passesVisualHitTest(el, rect) {
    const ix0 = Math.max(0, rect.left);
    const iy0 = Math.max(0, rect.top);
    const ix1 = Math.min(vw, rect.right);
    const iy1 = Math.min(vh, rect.bottom);
    const iw = ix1 - ix0;
    const ih = iy1 - iy0;
    if (iw < 2 || ih < 2) return false;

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
      if (isHitAccepted(hit, el)) return true;
    }
    return false;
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
    if (tag === 'h1' || tag === 'h2' || tag === 'h3') return 'heading';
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

  function extractIconClassLabel(el) {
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
          return subTokens.join(' ');
        }
      }
    }
    return '';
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
    if (ariaLabel) return { name: ariaLabel, source: 'aria-label' };

    const labelledBy = cleanText(el.getAttribute('aria-labelledby'));
    if (labelledBy) {
      const joined = labelledBy
        .split(/\s+/)
        .map(id => document.getElementById(id))
        .filter(Boolean)
        .map(n => cleanText(n.textContent))
        .filter(Boolean)
        .join(' ');
      if (joined) return { name: joined, source: 'aria-labelledby' };
    }

    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      const assoc = extractAssociatedLabel(el);
      if (assoc) return { name: assoc, source: 'label' };
      const itype = (el.getAttribute('type') || 'text').toLowerCase();
      if ((itype === 'submit' || itype === 'button' || itype === 'reset') && cleanText(el.value)) {
        return { name: cleanText(el.value), source: 'value' };
      }
    } else {
      const visText = visibleTextExcludingSvg(el);
      if (visText) return { name: visText.slice(0, 140), source: 'text' };
    }

    const titleAttr = cleanText(el.getAttribute('title'));
    if (titleAttr) return { name: titleAttr, source: 'title' };

    const tooltip = cleanText(
      el.getAttribute('data-tooltip') || el.getAttribute('data-original-title')
    );
    if (tooltip) return { name: tooltip, source: 'tooltip' };

    const svgTitleNode = el.querySelector('svg title');
    if (svgTitleNode && cleanText(svgTitleNode.textContent)) {
      return { name: cleanText(svgTitleNode.textContent), source: 'svg-title' };
    }
    const svgAria = el.querySelector('svg[aria-label]');
    if (svgAria && cleanText(svgAria.getAttribute('aria-label'))) {
      return { name: cleanText(svgAria.getAttribute('aria-label')), source: 'svg-aria' };
    }

    const imgAlt = el.querySelector('img[alt]');
    if (imgAlt && cleanText(imgAlt.getAttribute('alt'))) {
      return { name: cleanText(imgAlt.getAttribute('alt')), source: 'img-alt' };
    }

    const iconClass = extractIconClassLabel(el);
    if (iconClass) return { name: iconClass, source: 'icon-class' };

    if (tag === 'input' || tag === 'textarea') {
      const ph = cleanText(el.getAttribute('placeholder'));
      if (ph) return { name: ph, source: 'placeholder' };
    }

    const nameAttr = cleanText(el.getAttribute('name'));
    if (nameAttr) return { name: nameAttr, source: 'name-attr' };

    if (tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'password') {
      return { name: 'password', source: 'type' };
    }

    return { name: '', source: 'none' };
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
      } else if (rawVal.length > 0) {
        states.current_value = rawVal.slice(0, 120);
      }
    } else if (tag === 'textarea') {
      const rawVal = el.value || '';
      if (rawVal.length > 0) states.current_value = rawVal.slice(0, 120);
    } else if (tag === 'select') {
      const idx = el.selectedIndex;
      const opt = idx >= 0 && el.options ? el.options[idx] : null;
      const val = cleanText(opt ? (opt.text || opt.value) : el.value);
      if (val) states.current_value = val.slice(0, 120);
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

  function buildLocatorHintAndBaseKey(el, role, name, source, zone) {
    const testId = cleanText(
      el.getAttribute('data-testid') ||
      el.getAttribute('data-test') ||
      el.getAttribute('data-cy') ||
      el.getAttribute('data-qa')
    );
    if (testId) {
      return {
        locatorHint: `testid=${JSON.stringify(testId)}`,
        baseKey: `${zone}|testid:${testId}`,
      };
    }
    const elId = cleanText(el.getAttribute('id'));
    const stableId = elId && !/\d{5,}/.test(elId) ? elId : '';
    if (source === 'label' && name) {
      return {
        locatorHint: `label=${JSON.stringify(name)}`,
        baseKey: `${zone}|label:${role}:${name}`,
      };
    }
    if (source === 'placeholder' && name) {
      return {
        locatorHint: `placeholder=${JSON.stringify(name)}`,
        baseKey: `${zone}|placeholder:${role}:${name}`,
      };
    }
    if (name) {
      return {
        locatorHint: `role=${role}[name=${JSON.stringify(name)}]`,
        baseKey: stableId ? `${zone}|id:${stableId}` : `${zone}|role:${role}:${name}`,
      };
    }
    if (stableId) {
      return {
        locatorHint: `#${stableId}`,
        baseKey: `${zone}|id:${stableId}`,
      };
    }
    return {
      locatorHint: `role=${role}`,
      baseKey: `${zone}|role:${role}`,
    };
  }

  const candidates = Array.from(document.querySelectorAll(CANDIDATE_SELECTOR));
  let hiddenCount = 0;
  let occludedCount = 0;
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
    if (!passesVisualHitTest(el, rect)) {
      occludedCount += 1;
      continue;
    }

    const zone = resolveZone(el);
    const role = resolveRole(el);
    const { name, source } = resolveNameAndSource(el, role);
    const states = extractStates(el, role);
    const bbox = [
      Math.round(rect.left),
      Math.round(rect.top),
      Math.round(rect.width),
      Math.round(rect.height),
    ];
    const domPath = computeDomPath(el);
    const { locatorHint, baseKey } = buildLocatorHintAndBaseKey(el, role, name, source, zone);
    const seen = (keyCounts.get(baseKey) || 0) + 1;
    keyCounts.set(baseKey, seen);
    const stableKey = seen === 1 ? baseKey : `${baseKey}#${seen}`;

    rawVisible.push({
      role,
      name,
      tag: el.tagName.toLowerCase(),
      zone,
      bbox,
      states,
      stable_key: stableKey,
      locator_hint: locatorHint,
      dom_path: domPath,
    });
  }

  const items = rawVisible.map((item, idx) => ({
    node_id: `x${idx + 1}`,
    ...item,
  }));

  return {
    url: window.location.href,
    title: document.title || '',
    viewport: [vw, vh],
    excluded_hidden_count: hiddenCount,
    excluded_occluded_count: occludedCount,
    elements: items,
  };
}
"""


async def capture_xray_snapshot(page: Any) -> XRaySnapshot:
    """Capture a hit-tested, zoned, text-first XRaySnapshot from a live Playwright Page."""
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
        )
        for item in (raw.get("elements") or [])
    ]
    vp = raw.get("viewport") or [1280, 720]
    return XRaySnapshot(
        url=str(raw.get("url") or ""),
        title=str(raw.get("title") or ""),
        viewport=(int(vp[0]), int(vp[1])),
        elements=elements,
        excluded_hidden_count=int(raw.get("excluded_hidden_count") or 0),
        excluded_occluded_count=int(raw.get("excluded_occluded_count") or 0),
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


def _format_states(states: dict[str, Any]) -> str:
    if not states:
        return ""
    parts: list[str] = []
    for k, v in states.items():
        if isinstance(v, bool):
            parts.append(f"{k}={str(v).lower()}")
        else:
            parts.append(f'{k}="{v}"')
    return " {" + ", ".join(parts) + "}"


def format_for_llm(
    snapshot: XRaySnapshot,
    diff: XRayDiff | None = None,
    telemetry: StepTelemetry | None = None,
) -> str:
    """Render XRaySnapshot, mutation diff, and network/console telemetry into a token-efficient text prompt."""
    lines: list[str] = [
        (
            f'[PAGE] url={snapshot.url} | title="{snapshot.title}" '
            f"| visible={len(snapshot.elements)} | excluded={snapshot.excluded_total} "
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

    by_zone: dict[ScreenZone, list[XRayElement]] = {z: [] for z in _ZONE_DISPLAY_ORDER}
    for el in snapshot.elements:
        by_zone.setdefault(el.zone, []).append(el)

    lines.append("[ZONES]")
    for zone in _ZONE_DISPLAY_ORDER:
        z_items = by_zone.get(zone) or []
        if not z_items:
            continue
        lines.append(f"  [{zone.upper()}]")
        for el in z_items:
            x, y, w, h = el.bbox
            state_str = _format_states(el.states)
            lines.append(
                f'    {el.node_id} [{el.role}] "{el.name}"{state_str} '
                f"[{x},{y},{w},{h}] {el.locator_hint}"
            )

    return "\n".join(lines)
