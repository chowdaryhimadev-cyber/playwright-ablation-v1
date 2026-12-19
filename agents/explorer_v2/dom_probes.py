"""Browser-side JavaScript probes and interaction fallbacks for FlowExplorerV2."""
from __future__ import annotations

import json

DOM_PROBE_JS = r"""
() => {
  const vals = {};
  const invalid = {};
  const selectOptions = {};
  const controlStates = [];
  const roleCounts = {};
  let idx = 0;
  let loading = false;

  // Ancestor-aware visibility (catches opacity:0 / visibility:hidden / display:none on parents)
  const isVis = (el) => {
    if (!el || !el.isConnected) return false;
    const dlg = el.closest && el.closest('dialog');
    if (dlg && !dlg.open) return false;
    if (typeof el.checkVisibility === 'function') {
      try {
        if (!el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) {
          return false;
        }
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      } catch (_) {}
    }
    if (el.offsetParent === null) {
      const cs0 = window.getComputedStyle(el);
      if (!cs0 || cs0.position !== 'fixed') return false;
    }
    const cs = window.getComputedStyle(el);
    if (!cs || cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  // Fade-in safe visibility for transient toasts/snackbars (do not reject opacity:0 on mount)
  const isToastRenderable = (el) => {
    if (!el || !el.isConnected) return false;
    const dlg = el.closest && el.closest('dialog');
    if (dlg && !dlg.open) return false;
    const cs = window.getComputedStyle(el);
    if (!cs || cs.display === 'none' || cs.visibility === 'hidden') return false;
    return true;
  };

  // Ad / analytics / telemetry host filter (ported from browser-use DOMWatchdog)
  const AD_PATTERNS = [
    'doubleclick.net', 'googlesyndication.com', 'googletagmanager.com',
    'facebook.net', 'google-analytics.com', 'hotjar.com', 'clarity.ms',
    'mixpanel.com', 'segment.com', 'demdex.net', 'omtrdc.net', 'adobedtm.com',
    'newrelic.com', 'nr-data.net', 'connect.facebook.net', 'platform.twitter.com',
    'platform.linkedin.com', '/tracker/', '/collector/', '/beacon/', '/telemetry/',
    '/events/', '/eventBatch', '/metrics/'
  ];
  const isNoiseUrl = (url) => {
    const u = String(url || '').toLowerCase();
    if (!u || u.startsWith('data:') || u.length > 500) return true;
    return AD_PATTERNS.some((p) => u.includes(p));
  };

  // Install lightweight fetch/XHR in-flight tracker once per document
  if (!window.__qaNetHooksInstalled) {
    window.__qaNetHooksInstalled = true;
    window.__qaInflightMap = new Map();
    let reqSeq = 0;

    if (typeof window.fetch === 'function') {
      const origFetch = window.fetch;
      window.fetch = function (...args) {
        const rawUrl = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
        const tracked = !isNoiseUrl(rawUrl);
        const rid = tracked ? ++reqSeq : 0;
        if (tracked) {
          window.__qaInflightMap.set(rid, { url: String(rawUrl), start: performance.now() });
        }
        try {
          const p = origFetch.apply(this, args);
          if (tracked && p && typeof p.finally === 'function') {
            p.finally(() => { window.__qaInflightMap.delete(rid); });
          }
          return p;
        } catch (err) {
          if (tracked) window.__qaInflightMap.delete(rid);
          throw err;
        }
      };
    }

    if (typeof window.XMLHttpRequest === 'function' && window.XMLHttpRequest.prototype) {
      const origOpen = window.XMLHttpRequest.prototype.open;
      const origSend = window.XMLHttpRequest.prototype.send;
      window.XMLHttpRequest.prototype.open = function (method, url, ...rest) {
        this.__qaUrl = String(url || '');
        return origOpen.call(this, method, url, ...rest);
      };
      window.XMLHttpRequest.prototype.send = function (...args) {
        const rawUrl = this.__qaUrl || '';
        if (!isNoiseUrl(rawUrl)) {
          const rid = ++reqSeq;
          window.__qaInflightMap.set(rid, { url: rawUrl, start: performance.now() });
          const done = () => { window.__qaInflightMap.delete(rid); };
          this.addEventListener('loadend', done, { once: true });
          this.addEventListener('error', done, { once: true });
          this.addEventListener('abort', done, { once: true });
        }
        return origSend.apply(this, args);
      };
    }
  }

  const getFieldLabel = (el) => {
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return aria.trim();
    if (el.id) {
      try {
        const assoc = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (assoc) {
          const lt = (assoc.innerText || assoc.textContent || '').trim();
          if (lt) return lt.slice(0, 80);
        }
      } catch (_) {}
    }
    const wrapLabel = el.closest && el.closest('label');
    if (wrapLabel) {
      const wt = (wrapLabel.innerText || wrapLabel.textContent || '').trim();
      if (wt) return wt.slice(0, 80);
    }
    return (el.placeholder || el.id || el.name || '').trim();
  };

  const getImplicitRole = (el, tag, type) => {
    const explicit = (el.getAttribute && el.getAttribute('role') || '').trim().toLowerCase();
    if (explicit) return explicit;
    if (tag === 'select') return (el.multiple || (el.size && el.size > 1)) ? 'listbox' : 'combobox';
    if (type === 'checkbox') return 'checkbox';
    if (type === 'radio') return 'radio';
    if (type === 'number') return 'spinbutton';
    if (type === 'search') return 'searchbox';
    if (type === 'range') return 'slider';
    return 'textbox';
  };

  const getContainerInfo = (el) => {
    const c = el.closest && el.closest('[role="dialog"], [role="alertdialog"], dialog, [role="row"], tr, [role="listitem"], li, form, [role="region"], main');
    if (!c) return { container_role: '', container_name: '' };
    const cTag = (c.tagName || '').toLowerCase();
    const explicit = (c.getAttribute && c.getAttribute('role') || '').trim().toLowerCase();
    const cRole = explicit || (cTag === 'tr' ? 'row' : (cTag === 'li' ? 'listitem' : cTag));
    let cName = (c.getAttribute && c.getAttribute('aria-label') || '').trim();
    if (!cName) {
      const lb = (c.getAttribute && c.getAttribute('aria-labelledby') || '').trim();
      if (lb) {
        const parts = lb.split(/\s+/).map((id) => {
          const ref = document.getElementById(id);
          return ref ? (ref.innerText || ref.textContent || '').trim() : '';
        }).filter(Boolean);
        cName = parts.join(' ').trim();
      }
    }
    if (!cName && (cRole === 'row' || cRole === 'listitem')) {
      cName = (c.innerText || c.textContent || '').replace(/\s+/g, ' ').trim();
    }
    return { container_role: cRole, container_name: cName.slice(0, 80) };
  };

  const walk = (root) => {
    if (!root || !root.querySelectorAll) return;
    for (const el of root.querySelectorAll('input, textarea, select')) {
      const tag = (el.tagName || '').toLowerCase();
      const type = (el.type || '').toLowerCase();
      if (type === 'hidden' || type === 'submit' || type === 'button') continue;
      const accName = getFieldLabel(el);
      const lbl = accName || `${tag}_${idx}`;
      idx += 1;
      const key = vals[lbl] === undefined ? lbl : `${lbl}_${idx}`;
      if (type === 'password') {
        vals[key] = el.value ? '[FILLED]' : '';
      } else if (type === 'checkbox' || type === 'radio') {
        vals[key] = el.checked ? 'true' : 'false';
      } else {
        vals[key] = String(el.value || '').slice(0, 200);
      }
      const vis = isVis(el);
      const role = getImplicitRole(el, tag, type);
      const rIdx = vis ? (roleCounts[role] || 0) : 0;
      if (vis) roleCounts[role] = rIdx + 1;
      const selLabel = (tag === 'select' && el.selectedOptions && el.selectedOptions[0])
        ? String(el.selectedOptions[0].text || '').trim().slice(0, 120)
        : '';
      if (controlStates.length < 120) {
        const { container_role, container_name } = getContainerInfo(el);
        controlStates.push({
          key,
          tag,
          input_type: tag === 'select' ? (el.multiple ? 'select-multiple' : 'select-one') : type,
          role,
          accessible_name: accName.slice(0, 120),
          dom_value: type === 'password' ? (el.value ? '[FILLED]' : '') : String(el.value || '').slice(0, 200),
          selected_label: selLabel,
          checked: (type === 'checkbox' || type === 'radio') ? Boolean(el.checked) : null,
          disabled: Boolean(el.disabled),
          visible: Boolean(vis),
          container_role,
          container_name,
          role_index: rIdx,
        });
      }
      if (tag === 'select' && el.options && el.options.length > 0 && vis) {
        const opts = [];
        for (let oi = 0; oi < Math.min(el.options.length, 6); oi++) {
          const o = el.options[oi];
          const t = (o.text || '').trim();
          const v = String(o.value || '');
          if (t || v) opts.push({ text: t.slice(0, 40), value: v.slice(0, 40) });
        }
        if (opts.length > 0) {
          selectOptions[lbl] = { count: el.options.length, first_options: opts };
        }
      }
      if (isVis(el) && el.validity && !el.validity.valid && el.validationMessage) {
        invalid[key] = String(el.validationMessage).slice(0, 160);
      }
    }
    for (const errEl of root.querySelectorAll('.error, [role="alert"], [aria-invalid="true"]')) {
      if (!isVis(errEl)) continue;
      const et = (errEl.innerText || errEl.textContent || '').trim();
      if (et && et.length <= 160) invalid[`inline_${Object.keys(invalid).length}`] = et;
    }
    if (!loading) {
      for (const sp of root.querySelectorAll('[aria-busy="true"], [role="progressbar"], #spinner, .spinner, .loading, [class*="spinner"], [class*="loading"]')) {
        if (isVis(sp)) { loading = true; break; }
      }
    }
    for (const host of root.querySelectorAll('*')) {
      if (host.shadowRoot) walk(host.shadowRoot);
    }
  };
  walk(document);

  // Pending network requests (in-flight fetch/XHR + incomplete PerformanceResourceTiming)
  const now = performance.now();
  let pendingCount = 0;
  if (window.__qaInflightMap instanceof Map) {
    for (const [rid, info] of window.__qaInflightMap.entries()) {
      const age = now - info.start;
      if (age > 16000) {
        window.__qaInflightMap.delete(rid);
      } else {
        pendingCount += 1;
      }
    }
  }
  try {
    const resources = performance.getEntriesByType('resource') || [];
    const nonCrit = new Set(['img', 'image', 'icon', 'font']);
    for (const entry of resources) {
      if (entry.responseEnd !== 0) continue;
      const url = entry.name || '';
      if (isNoiseUrl(url)) continue;
      const dur = now - entry.startTime;
      if (dur > 10000) continue;
      const rType = entry.initiatorType || 'unknown';
      if (nonCrit.has(rType) && dur > 3000) continue;
      if (/\.(jpg|jpeg|png|gif|webp|svg|ico)(\?|$)/i.test(url) && dur > 3000) continue;
      pendingCount += 1;
    }
  } catch (_) {}

  const docLoading = document.readyState !== 'complete';
  const networkBusy = docLoading || pendingCount > 0;

  // Viewport + scroll geometry (matches browser-use PageInfo / browser-harness page_info)
  const de = document.documentElement || document.body;
  const vw = Math.round(window.innerWidth || (de ? de.clientWidth : 1280));
  const vh = Math.round(window.innerHeight || (de ? de.clientHeight : 720));
  const pw = Math.round(de ? Math.max(de.scrollWidth || 0, vw) : vw);
  const ph = Math.round(de ? Math.max(de.scrollHeight || 0, vh) : vh);
  const sx = Math.round(window.scrollX || (de ? de.scrollLeft : 0) || 0);
  const sy = Math.round(window.scrollY || (de ? de.scrollTop : 0) || 0);
  const pageInfo = {
    viewport_width: vw,
    viewport_height: vh,
    page_width: pw,
    page_height: ph,
    scroll_x: sx,
    scroll_y: sy,
    pixels_above: Math.max(0, sy),
    pixels_below: Math.max(0, ph - vh - sy),
  };

  // Fade-in safe MutationObserver for transient toasts/snackbars
  if (!window.__qaToastObserverInstalled) {
    window.__qaToastObserverInstalled = true;
    window.__qaTransientEvents = [];
    const seenToast = new Set();
    const toastSel = '[role="alert"], [role="status"], [aria-live], .snackbar, .toast, [class*="snackbar"], [class*="toast"]';
    const recToast = (el) => {
      if (!el || el.nodeType !== 1) return;
      const hits = [];
      if (el.matches && el.matches(toastSel)) hits.push(el);
      if (el.querySelectorAll) {
        for (const ch of el.querySelectorAll(toastSel)) hits.push(ch);
      }
      for (const t of hits) {
        if (!isToastRenderable(t)) continue;
        const txt = (t.innerText || t.textContent || '').trim().replace(/\s+/g, ' ');
        if (txt.length < 3 || txt.length > 200 || seenToast.has(txt)) continue;
        seenToast.add(txt);
        const r = (t.getAttribute && t.getAttribute('role')) || 'status';
        window.__qaTransientEvents.push({ role: String(r), text: txt });
      }
    };
    try {
      const obs = new MutationObserver((muts) => {
        for (const m of muts) {
          if (m.type === 'childList') {
            for (const n of m.addedNodes) recToast(n);
          } else if (m.type === 'attributes') {
            recToast(m.target);
          }
        }
      });
      if (document.documentElement) {
        obs.observe(document.documentElement, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ['class', 'style', 'open', 'aria-hidden'],
        });
      }
    } catch (_) {}
  }

  const drainedToasts = Array.isArray(window.__qaTransientEvents)
    ? window.__qaTransientEvents.splice(0, 20)
    : [];

  return {
    values: vals,
    invalid,
    loading,
    network_busy: networkBusy,
    pending_requests: pendingCount,
    page_info: pageInfo,
    select_options: selectOptions,
    transient_events: drainedToasts,
    control_states: controlStates,
  };
}
"""


def build_occluded_click_fallback_js(role: str, name: str, container_anchor: str = "") -> str:
    """Return JS that locates a clipped/occluded control and clicks its visible label/wrapper or element."""
    template = r"""
() => {
  const targetRole = __ROLE__;
  const targetName = __NAME__;
  const containerAnchor = __ANCHOR__;
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const tName = norm(targetName);
  const tAnchor = norm(containerAnchor);

  const isVis = (el) => {
    if (!el || !el.isConnected) return false;
    if (typeof el.checkVisibility === 'function') {
      try {
        if (!el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return false;
      } catch (_) {}
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  const labelFor = (el) => {
    const aria = el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('title'));
    if (aria) return norm(aria);
    if (el.id) {
      try {
        const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (lbl) return norm(lbl.innerText || lbl.textContent);
      } catch (_) {}
    }
    const wrap = el.closest && el.closest('label');
    if (wrap) return norm(wrap.innerText || wrap.textContent);
    if (el.parentElement) {
      const pTxt = norm(el.parentElement.innerText || el.parentElement.textContent);
      if (pTxt && pTxt.length <= 80) return pTxt;
    }
    return norm(el.innerText || el.textContent || el.value || '');
  };

  const findVisibleWrapper = (el) => {
    if (el.tagName === 'INPUT' && el.id) {
      try {
        const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (lbl && isVis(lbl)) return lbl;
      } catch (_) {}
    }
    const wrapLabel = el.closest && el.closest('label');
    if (wrapLabel && isVis(wrapLabel)) return wrapLabel;
    let cur = el.parentElement;
    for (let depth = 0; depth < 4 && cur; depth++) {
      const cs = window.getComputedStyle(cur);
      if (isVis(cur) && (cs.cursor === 'pointer' || cur.getAttribute('role') === 'button' || cur.tagName === 'LABEL')) {
        return cur;
      }
      cur = cur.parentElement;
    }
    return null;
  };

  const selectorByRole = {
    checkbox: 'input[type="checkbox"], [role="checkbox"]',
    radio: 'input[type="radio"], [role="radio"]',
    switch: 'input[type="checkbox"], [role="switch"]',
    button: 'button, input[type="button"], input[type="submit"], [role="button"]',
    link: 'a, [role="link"]',
    tab: '[role="tab"]',
    menuitem: '[role="menuitem"]',
    option: '[role="option"]',
  };

  const sel = selectorByRole[targetRole] || 'button, a, input, label, [role], [tabindex]';
  const all = Array.from(document.querySelectorAll(sel));

  const matches = all.filter((el) => {
    const l = labelFor(el);
    if (!tName) return false;
    const nameMatch = l === tName || l.includes(tName);
    if (!nameMatch) return false;
    if (tAnchor) {
      const anc = el.closest('tr, li, article, section, [role="row"], [role="listitem"]');
      if (anc && !norm(anc.innerText || anc.textContent).includes(tAnchor)) return false;
    }
    return true;
  });

  // Prefer exact label match first
  matches.sort((a, b) => (labelFor(a) === tName ? -1 : 1) - (labelFor(b) === tName ? -1 : 1));

  const target = matches[0] || null;
  if (!target) {
    // Secondary fallback: visible clickable label/div matching exact text
    const textEls = Array.from(document.querySelectorAll('label, span, div, button, a')).filter((el) => {
      if (!isVis(el)) return false;
      const txt = norm(el.innerText || el.textContent);
      if (txt !== tName) return false;
      const cs = window.getComputedStyle(el);
      return el.tagName === 'LABEL' || el.tagName === 'BUTTON' || el.tagName === 'A' || cs.cursor === 'pointer';
    });
    if (textEls.length > 0) {
      const hit = textEls[0];
      hit.scrollIntoView({ block: 'center', inline: 'center' });
      hit.click();
      return {
        clicked: true,
        method: 'visible_text_click',
        tag: hit.tagName.toLowerCase(),
        text: (hit.innerText || hit.textContent || '').trim().slice(0, 80),
      };
    }
    return { clicked: false, reason: 'target_not_found' };
  }

  // Check occlusion via elementFromPoint (ported from browser-use _check_element_occlusion)
  const wrapper = findVisibleWrapper(target);
  const r = target.getBoundingClientRect();
  let occluded = r.width <= 1 || r.height <= 1 || !isVis(target);
  if (!occluded) {
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const atPoint = document.elementFromPoint(cx, cy);
    if (atPoint && atPoint !== target && !target.contains(atPoint) && !atPoint.contains(target)) {
      occluded = true;
    }
  }

  const clickEl = (occluded && wrapper) ? wrapper : target;
  try {
    clickEl.scrollIntoView({ block: 'center', inline: 'center' });
  } catch (_) {}

  const preChecked = typeof target.checked === 'boolean' ? target.checked : null;
  clickEl.click();

  // If clicking the wrapper didn't toggle a checkbox/radio, fall back to direct input.click()
  if (preChecked !== null && target.checked === preChecked && clickEl !== target) {
    target.click();
  }

  return {
    clicked: true,
    method: clickEl === wrapper ? 'wrapper_js_click' : 'direct_js_click',
    tag: clickEl.tagName.toLowerCase(),
    text: (clickEl.innerText || clickEl.textContent || targetName || '').trim().slice(0, 80),
    toggled: preChecked !== null ? (target.checked !== preChecked) : null,
  };
}
"""
    return (
        template.replace("__ROLE__", json.dumps((role or "").strip().lower()))
        .replace("__NAME__", json.dumps((name or "").strip()))
        .replace("__ANCHOR__", json.dumps((container_anchor or "").strip()))
    )


def build_clear_and_set_input_js(target_name: str, value: str, *, clear_only: bool = False) -> str:
    """Return JS to clear or set a React/Vue/Angular controlled input using prototype-safe native setters."""
    template = r"""
() => {
  const targetName = __TARGET_NAME__;
  const newValue = __VALUE__;
  const clearOnly = __CLEAR_ONLY__;
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const tName = norm(targetName);

  const labelFor = (el) => {
    const aria = el.getAttribute && el.getAttribute('aria-label');
    if (aria) return norm(aria);
    if (el.id) {
      try {
        const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (lbl) return norm(lbl.innerText || lbl.textContent);
      } catch (_) {}
    }
    const wrap = el.closest && el.closest('label');
    if (wrap) return norm(wrap.innerText || wrap.textContent);
    return norm(el.placeholder || el.name || el.id || '');
  };

  const isEditable = (el) => {
    if (!el) return false;
    const tag = (el.tagName || '').toLowerCase();
    return tag === 'input' || tag === 'textarea' || el.isContentEditable === true;
  };

  let el = null;
  if (isEditable(document.activeElement)) {
    const activeLbl = labelFor(document.activeElement);
    if (!tName || activeLbl === tName || activeLbl.includes(tName)) {
      el = document.activeElement;
    }
  }
  if (!el) {
    const candidates = Array.from(document.querySelectorAll('input, textarea, [contenteditable="true"], [contenteditable=""]'));
    el = candidates.find((c) => {
      const type = (c.type || '').toLowerCase();
      if (type === 'hidden' || type === 'submit' || type === 'button' || type === 'checkbox' || type === 'radio') return false;
      const lbl = labelFor(c);
      return tName && (lbl === tName || lbl.includes(tName));
    }) || null;
  }
  if (!el) return { ok: false, reason: 'input_not_found' };

  el.focus();
  if (el.isContentEditable) {
    el.textContent = newValue;
  } else if (el.value !== undefined) {
    let desc = null;
    if (el instanceof HTMLInputElement) {
      desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
    } else if (el instanceof HTMLTextAreaElement) {
      desc = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
    }
    if (desc && desc.set) {
      try { desc.set.call(el, newValue); } catch (_) { el.value = newValue; }
    } else {
      el.value = newValue;
    }
  }

  try {
    el.dispatchEvent(new InputEvent('input', { bubbles: true, cancelable: true, data: newValue, inputType: clearOnly ? 'deleteContentBackward' : 'insertText' }));
  } catch (_) {
    el.dispatchEvent(new Event('input', { bubbles: true, cancelable: true }));
  }
  el.dispatchEvent(new Event('change', { bubbles: true, cancelable: true }));

  const actual = el.value !== undefined ? String(el.value) : String(el.textContent || '');
  return { ok: true, value: actual, tag: (el.tagName || '').toLowerCase() };
}
"""
    return (
        template.replace("__TARGET_NAME__", json.dumps((target_name or "").strip()))
        .replace("__VALUE__", json.dumps(value or ""))
        .replace("__CLEAR_ONLY__", "true" if clear_only else "false")
    )


def build_aria_select_js(target_name: str, option_value: str) -> str:
    """Return JS to select an option in native <select>, ARIA combobox, or custom listbox dropdowns."""
    template = r"""
() => {
  const targetName = __TARGET_NAME__;
  const optionVal = __OPTION_VALUE__;
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const tName = norm(targetName);
  const tOpt = norm(optionVal);

  const labelFor = (el) => {
    const aria = el.getAttribute && el.getAttribute('aria-label');
    if (aria) return norm(aria);
    if (el.id) {
      try {
        const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (lbl) return norm(lbl.innerText || lbl.textContent);
      } catch (_) {}
    }
    return norm(el.name || el.id || el.innerText || el.textContent || '');
  };

  // 1. Try native <select>
  const selects = Array.from(document.querySelectorAll('select'));
  const sel = selects.find((s) => !tName || labelFor(s) === tName || labelFor(s).includes(tName)) || (selects.length === 1 ? selects[0] : null);
  if (sel) {
    const opts = Array.from(sel.options || []);
    const match = opts.find((o) => norm(o.text) === tOpt || norm(o.value) === tOpt)
      || opts.find((o) => norm(o.text).includes(tOpt));
    if (match) {
      sel.focus();
      sel.value = match.value;
      match.selected = true;
      sel.selectedIndex = match.index;
      sel.dispatchEvent(new Event('input', { bubbles: true, cancelable: true }));
      sel.dispatchEvent(new Event('change', { bubbles: true, cancelable: true }));
      sel.blur();
      return { ok: sel.value === match.value, value: sel.value, method: 'native_select' };
    }
    return {
      ok: false,
      reason: 'option_not_found',
      available_options: opts.slice(0, 10).map((o) => (o.text || o.value || '').trim()),
    };
  }

  // 2. Try ARIA combobox / open listbox options
  const comboboxes = Array.from(document.querySelectorAll('[role="combobox"], [aria-haspopup="listbox"]'));
  const combo = comboboxes.find((c) => !tName || labelFor(c) === tName || labelFor(c).includes(tName)) || comboboxes[0];
  if (combo) {
    const ariaControls = combo.getAttribute('aria-controls');
    let listbox = ariaControls ? document.getElementById(ariaControls) : null;
    if (!listbox) {
      combo.focus();
      combo.click();
      listbox = (ariaControls ? document.getElementById(ariaControls) : null)
        || document.querySelector('[role="listbox"]');
    }
    const scope = listbox || document;
    const items = Array.from(scope.querySelectorAll('[role="option"], [role="menuitem"]'));
    const hit = items.find((i) => norm(i.innerText || i.textContent) === tOpt || norm(i.getAttribute('data-value')) === tOpt)
      || items.find((i) => norm(i.innerText || i.textContent).includes(tOpt));
    if (hit) {
      hit.click();
      return { ok: true, value: (hit.innerText || hit.textContent || '').trim(), method: 'aria_combobox' };
    }
    return {
      ok: false,
      reason: 'aria_option_not_found',
      available_options: items.slice(0, 10).map((i) => (i.innerText || i.textContent || '').trim()),
    };
  }

  return { ok: false, reason: 'dropdown_not_found' };
}
"""
    return (
        template.replace("__TARGET_NAME__", json.dumps((target_name or "").strip()))
        .replace("__OPTION_VALUE__", json.dumps((option_value or "").strip()))
    )


def build_scroll_js(direction: str = "down", amount: int = 600) -> str:
    """Return JS to scroll the viewport (or largest scrollable container if window does not move)."""
    dy = abs(int(amount or 600))
    if (direction or "down").strip().lower() == "up":
        dy = -dy
    template = r"""
() => {
  const dy = __DY__;
  const de = document.documentElement || document.body;
  const beforeY = window.scrollY || (de ? de.scrollTop : 0) || 0;
  window.scrollBy({ top: dy, left: 0, behavior: 'instant' });
  let afterY = window.scrollY || (de ? de.scrollTop : 0) || 0;
  let containerScrolled = false;

  if (Math.abs(afterY - beforeY) < 2) {
    // Fallback: scroll the largest visible overflow container
    let best = null;
    let bestArea = 0;
    for (const el of document.querySelectorAll('main, section, div, [role="grid"], [role="region"]')) {
      if (el.scrollHeight <= el.clientHeight + 20) continue;
      const cs = window.getComputedStyle(el);
      if (!cs || (cs.overflowY !== 'auto' && cs.overflowY !== 'scroll')) continue;
      const r = el.getBoundingClientRect();
      const area = r.width * r.height;
      if (area > bestArea && r.width > 100 && r.height > 100) {
        bestArea = area;
        best = el;
      }
    }
    if (best) {
      const bTop = best.scrollTop;
      best.scrollTop += dy;
      containerScrolled = Math.abs(best.scrollTop - bTop) >= 2;
      afterY = best.scrollTop;
    }
  }

  const vh = Math.round(window.innerHeight || (de ? de.clientHeight : 720));
  const ph = Math.round(de ? Math.max(de.scrollHeight || 0, vh) : vh);
  const sy = Math.round(window.scrollY || (de ? de.scrollTop : 0) || 0);
  return {
    scrolled: Math.abs(afterY - beforeY) >= 2 || containerScrolled,
    scroll_y: sy,
    pixels_above: Math.max(0, sy),
    pixels_below: Math.max(0, ph - vh - sy),
  };
}
"""
    return template.replace("__DY__", str(dy))
