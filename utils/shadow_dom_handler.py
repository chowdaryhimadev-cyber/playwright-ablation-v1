"""
utils/shadow_dom_handler.py — Deep Shadow DOM & Nested Iframe Piercer
Protocol: AGENTS.md Protocol v5 (Deterministic, Enterprise-Grade, Zero Static Data)

Recursively descends open Shadow Roots and nested iframes to extract interactive
elements (Stripe, Auth0, Web Components, Dialogs) invisible to standard AX dumps.
"""

from __future__ import annotations

import json
import re
from typing import Optional, List, Dict, Any

from logger import StructuredLogger

log = StructuredLogger("ShadowDOMHandler")

# Advanced JS crawler that traverses open shadow roots and accessible iframes
_DEEP_INSPECTOR_JS = """
() => {
  const results = [];
  const visitedRoots = new Set();

  function sanitize(str) {
    if (!str) return '';
    return str.replace(/\\s+/g, ' ').trim().slice(0, 100);
  }

  function getElementDescriptor(el, frameSelector, inShadow) {
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const ariaLabel = sanitize(el.getAttribute('aria-label') || '');
    const placeholder = sanitize(el.getAttribute('placeholder') || '');
    const testId = sanitize(el.getAttribute('data-testid') || el.getAttribute('data-test') || '');
    const type = (el.getAttribute('type') || '').toLowerCase();
    const innerText = sanitize(el.innerText || el.textContent || '');

    const isInteractive = (
      ['button', 'input', 'select', 'textarea', 'a'].includes(tag) ||
      ['button', 'link', 'textbox', 'searchbox', 'checkbox', 'radio',
       'combobox', 'menuitem', 'tab', 'switch', 'option'].includes(role)
    );

    if (isInteractive && (ariaLabel || placeholder || testId || innerText)) {
      return {
        tag: tag,
        role: role || (tag === 'a' ? 'link' : (tag === 'input' ? (type === 'submit' ? 'button' : 'textbox') : tag)),
        ariaLabel: ariaLabel,
        placeholder: placeholder,
        testId: testId,
        innerText: innerText,
        type: type,
        inShadowDOM: inShadow,
        parentIframe: frameSelector || null
      };
    }
    return null;
  }

  function crawlNode(node, frameSelector, depth) {
    if (!node || depth > 10) return;

    // 1. If this node is an interactive element, evaluate it
    if (node.nodeType === 1) {
      const desc = getElementDescriptor(node, frameSelector, visitedRoots.has(node.getRootNode()));
      if (desc) {
        results.push(desc);
      }

      // 2. If it is an iframe, inspect its frame context
      if (node.tagName.toLowerCase() === 'iframe') {
        const title = sanitize(node.getAttribute('title') || '');
        const name = sanitize(node.getAttribute('name') || '');
        const id = sanitize(node.getAttribute('id') || '');
        const src = sanitize(node.getAttribute('src') || '');

        let currentFrameSel = '';
        if (title) currentFrameSel = `iframe[title="${title}"]`;
        else if (name) currentFrameSel = `iframe[name="${name}"]`;
        else if (id) currentFrameSel = `iframe#${id}`;
        else if (src) currentFrameSel = `iframe[src*="${src.split('?')[0].slice(-30)}"]`;
        else currentFrameSel = 'iframe';

        try {
          const frameDoc = node.contentDocument || (node.contentWindow && node.contentWindow.document);
          if (frameDoc && frameDoc.body) {
            crawlNode(frameDoc.body, currentFrameSel, depth + 1);
          }
        } catch (_) {
          // Cross-origin iframe direct access blocked by SOP
          // Record frame shell so Surgeon can generate frameLocator if needed
          results.push({
            tag: 'iframe',
            role: 'iframe',
            ariaLabel: title || name || id || 'embedded-frame',
            placeholder: '',
            testId: '',
            innerText: '',
            type: '',
            inShadowDOM: false,
            parentIframe: currentFrameSel,
            isCrossoriginFrame: true
          });
        }
      }

      // 3. If element hosts a Shadow Root, enter it
      if (node.shadowRoot && !visitedRoots.has(node.shadowRoot)) {
        visitedRoots.add(node.shadowRoot);
        const shadowChildren = node.shadowRoot.children;
        for (let i = 0; i < shadowChildren.length; i++) {
          crawlNode(shadowChildren[i], frameSelector, depth + 1);
        }
      }
    }

    // 4. Traverse light DOM child nodes
    const children = node.children;
    if (children) {
      for (let i = 0; i < children.length; i++) {
        crawlNode(children[i], frameSelector, depth);
      }
    }
  }

  // Start crawl from top-level document body
  if (document.body) {
    crawlNode(document.body, null, 0);
  }

  return results.slice(0, 50); // Cap at 50 to prevent token bloat
}
"""


def _map_to_locator_dict(el: Dict[str, Any], source: str = "shadow_dom") -> Optional[Dict[str, Any]]:
    """
    Converts a JS-extracted element dict into a canonical HandoffContract locator dict.
    Generates standard, modern Playwright expressions without deprecated pierce/ prefixes.
    """
    role = (el.get("role") or el.get("tag") or "generic").lower()
    aria_label = (el.get("ariaLabel") or "").strip()
    placeholder = (el.get("placeholder") or "").strip()
    testid = (el.get("testId") or "").strip()
    inner_text = (el.get("innerText") or "").strip()
    parent_iframe = el.get("parentIframe")
    in_shadow = bool(el.get("inShadowDOM"))

    name = aria_label or placeholder or inner_text
    if not name:
        return None

    name = re.sub(r'\s+', ' ', name).strip()
    if len(name) < 2:
        return None

    # Determine base locator expression
    if testid:
        inner_expr = f"getByTestId('{testid}')"
    elif role in ("button", "link", "tab", "combobox", "checkbox", "radio", "textbox"):
        inner_expr = f"getByRole('{role}', {{ name: '{name[:40]}' }})"
    elif placeholder:
        inner_expr = f"getByPlaceholder('{placeholder[:40]}')"
    else:
        inner_expr = f"getByText('{name[:40]}')"

    # If scoped inside an iframe, wrap with frameLocator
    if parent_iframe:
        if "'" in parent_iframe:
            frame_call = f'page.frameLocator("{parent_iframe}")'
        else:
            frame_call = f"page.frameLocator('{parent_iframe}')"
        pw_expr = f"{frame_call}.{inner_expr}.first()"
        source_label = "nested_iframe"
    else:
        pw_expr = f"this.{inner_expr}.first()"
        source_label = "shadow_dom" if in_shadow else "light_dom"

    return {
        "role": role,
        "name": name,
        "playwright": pw_expr,
        "type": "stable",
        "placeholder": placeholder or None,
        "testid": testid or None,
        "level": None,
        "source": source_label,
        "parent_iframe": parent_iframe,
        "in_shadow_dom": in_shadow
    }


async def pierce_and_extract(mcp_bridge: Any, base_url: str = "") -> List[Dict[str, Any]]:
    """
    Uses Playwright MCP bridge to recursively pierce shadow roots and iframes,
    returning clean, validated locator dictionaries.
    """
    results: List[Dict[str, Any]] = []

    try:
        raw_elements = await mcp_bridge.call_tool(
            "browser_evaluate",
            {"function": _DEEP_INSPECTOR_JS}
        )

        elements_list = (
            json.loads(raw_elements)
            if isinstance(raw_elements, str) and raw_elements.startswith("[")
            else (raw_elements if isinstance(raw_elements, list) else [])
        )

        for el in elements_list:
            if not isinstance(el, dict):
                continue
            loc = _map_to_locator_dict(el)
            if loc:
                results.append(loc)

        if results:
            log.info(
                "deep_piercing_locators_extracted",
                count=len(results),
                iframes=len([r for r in results if r.get("parent_iframe")]),
                shadow_dom=len([r for r in results if r.get("in_shadow_dom")]),
                url=base_url
            )
        else:
            log.info("no_deep_elements_found", url=base_url)

    except Exception as e:
        log.warning("deep_pierce_extraction_failed", error=str(e)[:200])

    return results
