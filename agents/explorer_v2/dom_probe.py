"""In-browser MutationObserver probe scripts and Python deduplication helpers."""
from __future__ import annotations

from typing import Any

INSTALL_MUTATION_OBSERVER_JS = r"""() => {
  try {
    if (!Array.isArray(window.__haviMutationBuffer)) {
      window.__haviMutationBuffer = [];
    }
    if (window.__haviMutationObserverInstalled) {
      return { installed: true, already: true };
    }
    const MAX_BUFFER = 200;
    const LIVE_SEL = '[role="alert"], [role="status"], [role="dialog"], [role="alertdialog"], [aria-live="polite"], [aria-live="assertive"], [aria-invalid="true"], [aria-errormessage]';
    const pushEvent = (ev) => {
      const buf = window.__haviMutationBuffer;
      if (buf.length >= MAX_BUFFER) {
        buf.shift();
      }
      buf.push(ev);
    };
    const inspectNode = (node) => {
      const el = node && node.nodeType === 1 ? node : (node && node.parentElement ? node.parentElement : null);
      if (!el) return null;
      const liveAncestor = el.closest ? el.closest(LIVE_SEL) : null;
      const targetEl = liveAncestor || el;
      const role = (targetEl.getAttribute && (targetEl.getAttribute('role') || '')) || '';
      const ariaLive = (targetEl.getAttribute && (targetEl.getAttribute('aria-live') || '')) || '';
      const ariaInvalid = (el.getAttribute && (el.getAttribute('aria-invalid') || '')) || '';
      const ariaErr = (el.getAttribute && (el.getAttribute('aria-errormessage') || '')) || '';
      const rawText = (el.innerText !== undefined ? el.innerText : (node.textContent || '')) || '';
      const text = rawText.replace(/\s+/g, ' ').trim().slice(0, 200);
      if (!text && !ariaInvalid && !ariaErr && !['alert', 'status', 'dialog', 'alertdialog'].includes(role)) {
        return null;
      }
      const isLive = Boolean(
        liveAncestor ||
        ['alert', 'status', 'dialog', 'alertdialog'].includes(role) ||
        ariaLive === 'polite' ||
        ariaLive === 'assertive' ||
        ariaInvalid === 'true' ||
        Boolean(ariaErr)
      );
      return {
        ts_ms: Date.now(),
        role,
        aria_live: ariaLive,
        aria_invalid: ariaInvalid,
        aria_errormessage: ariaErr,
        text,
        is_live_region: isLive,
      };
    };

    const obs = new MutationObserver((mutations) => {
      for (const m of mutations) {
        if (m.type === 'childList') {
          for (const n of m.addedNodes) {
            const info = inspectNode(n);
            if (info) pushEvent({ ...info, kind: 'added' });
          }
          for (const n of m.removedNodes) {
            const info = inspectNode(n);
            if (info && info.is_live_region) pushEvent({ ...info, kind: 'removed' });
          }
        } else if (m.type === 'characterData') {
          const info = inspectNode(m.target);
          if (info) pushEvent({ ...info, kind: 'text_change' });
        } else if (m.type === 'attributes') {
          const info = inspectNode(m.target);
          if (info) pushEvent({ ...info, kind: 'attr_change' });
        }
      }
    });

    const root = document.body || document.documentElement;
    if (root) {
      obs.observe(root, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: ['role', 'aria-live', 'aria-invalid', 'aria-errormessage', 'open', 'hidden'],
      });
      window.__haviMutationObserver = obs;
      window.__haviMutationObserverInstalled = true;
    }
    return { installed: Boolean(window.__haviMutationObserverInstalled), already: false };
  } catch (e) {
    return { installed: false, error: String(e) };
  }
}"""

DRAIN_MUTATION_OBSERVER_JS = r"""() => {
  try {
    const raw = Array.isArray(window.__haviMutationBuffer) ? window.__haviMutationBuffer : [];
    window.__haviMutationBuffer = [];
    const deduped = [];
    for (const item of raw) {
      const prev = deduped.length ? deduped[deduped.length - 1] : null;
      if (
        prev &&
        prev.kind === item.kind &&
        (prev.role || '') === (item.role || '') &&
        (prev.text || '') === (item.text || '')
      ) {
        prev.seen_count = (prev.seen_count || 1) + 1;
      } else {
        deduped.push({ ...item, seen_count: item.seen_count || 1 });
      }
    }
    const live = deduped.filter((x) => x.is_live_region);
    const generic = deduped.filter((x) => !x.is_live_region);
    return [...live, ...generic];
  } catch (e) {
    return [];
  }
}"""


def dedupe_and_prioritize_mutations(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate consecutive identical mutation events and prioritize live-region entries."""
    deduped: list[dict[str, Any]] = []
    for item in events:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()[:200]
        role = str(item.get("role") or "")
        kind = str(item.get("kind") or "added")
        if (
            not text
            and not item.get("aria_invalid")
            and not item.get("aria_errormessage")
            and role not in ("alert", "status", "dialog", "alertdialog")
        ):
            continue
        prev = deduped[-1] if deduped else None
        if prev and prev.get("kind") == kind and prev.get("role", "") == role and prev.get("text", "") == text:
            prev["seen_count"] = int(prev.get("seen_count", 1)) + int(item.get("seen_count", 1))
        else:
            entry = dict(item)
            entry["kind"] = kind
            entry["role"] = role
            entry["text"] = text
            entry["seen_count"] = int(item.get("seen_count", 1))
            deduped.append(entry)
    live = [x for x in deduped if x.get("is_live_region")]
    generic = [x for x in deduped if not x.get("is_live_region")]
    return live + generic
