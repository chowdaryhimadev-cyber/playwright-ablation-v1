"""Live-verified Playwright locator capture for Explorer v2 -> v3 grounded compiler.

Uses Playwright's OWN locator engine (`page.getByRole`, `page.getByTestId`, `.filter`,
`.count() === 1`, and `elementHandle` DOM identity check) inside `browser_run_code_unsafe`
so there is ZERO counting drift between capture and replay. Zero site-specific hardcoding.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Mapping, Optional

import structlog

log = structlog.get_logger(__name__)

_TEST_ID_ATTRS = ("data-testid", "data-test", "data-cy")


def build_dom_metadata_extractor_js(role_hint: str = "", name_hint: str = "") -> str:
    """Return an element-level JS function `(el) => meta` that extracts real DOM attributes
    and ordered real DOM ancestor container candidates (never guessing counts in JS)."""
    role_json = json.dumps((role_hint or "").strip().lower())
    name_json = json.dumps((name_hint or "").strip())
    return f"""(el) => {{
  const ROLE_HINT = {role_json};
  const NAME_HINT = {name_json};
  const TEST_ID_ATTRS = ["data-testid", "data-test", "data-cy"];
  const LANDMARK_ROLES = new Set([
    "dialog", "alertdialog", "form", "navigation", "banner",
    "main", "complementary", "contentinfo", "region", "search"
  ]);
  const ITEM_ROLES = new Set(["listitem", "row", "article", "treeitem", "option", "tabpanel"]);
  const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
  const isPriceLike = (s) => /^(?:[$€£¥₹]|USD|EUR|GBP)\\s*\\d[\\d,]*(?:\\.\\d{{1,2}})?$/i.test(s);

  if (!el || el.nodeType !== 1) return {{ ok: false, error: "non_element" }};

  const isVisible = (node) => {{
    if (!node || node.nodeType !== 1) return false;
    try {{
      const st = window.getComputedStyle(node);
      if (!st || st.display === "none" || st.visibility === "hidden") return false;
      const r = node.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    }} catch (_) {{
      return true;
    }}
  }};

  const getImplicitRole = (node) => {{
    const explicit = norm(node.getAttribute("role")).toLowerCase();
    if (explicit) return explicit;
    const tag = (node.tagName || "").toLowerCase();
    if (tag === "button") return "button";
    if (tag === "a" && node.hasAttribute("href")) return "link";
    if (tag === "select") return "combobox";
    if (tag === "textarea") return "textbox";
    if (tag === "input") {{
      const t = (node.getAttribute("type") || "text").toLowerCase();
      if (t === "button" || t === "submit" || t === "reset") return "button";
      if (t === "checkbox") return "checkbox";
      if (t === "radio") return "radio";
      if (t === "search") return "searchbox";
      if (t === "number") return "spinbutton";
      if (t === "hidden") return "";
      return "textbox";
    }}
    if (/^h[1-6]$/.test(tag)) return "heading";
    if (tag === "li") return "listitem";
    if (tag === "tr") return "row";
    if (tag === "td") return "cell";
    if (tag === "th") return "columnheader";
    if (tag === "dialog") return "dialog";
    if (tag === "form") return "form";
    if (tag === "nav") return "navigation";
    if (tag === "main") return "main";
    if (tag === "header") return "banner";
    if (tag === "footer") return "contentinfo";
    if (tag === "aside") return "complementary";
    if (tag === "article") return "article";
    if (tag === "section" && (node.getAttribute("aria-label") || node.getAttribute("aria-labelledby"))) return "region";
    if (tag === "option") return "option";
    if (tag === "img") return "img";
    return "";
  }};

  const getLabelText = (node) => {{
    const ariaLabel = norm(node.getAttribute("aria-label"));
    if (ariaLabel) return ariaLabel;
    const labelledBy = norm(node.getAttribute("aria-labelledby"));
    if (labelledBy) {{
      const parts = labelledBy.split(/\\s+/).map((id) => {{
        const refEl = document.getElementById(id);
        return refEl ? norm(refEl.innerText || refEl.textContent) : "";
      }}).filter(Boolean);
      if (parts.length) return parts.join(" ");
    }}
    const id = node.getAttribute("id");
    if (id) {{
      try {{
        const lbl = document.querySelector(`label[for="${{CSS.escape(id)}}"]`);
        if (lbl) {{
          const t = norm(lbl.innerText || lbl.textContent);
          if (t) return t;
        }}
      }} catch (_) {{}}
    }}
    const encLabel = node.closest ? node.closest("label") : null;
    if (encLabel) {{
      const clone = encLabel.cloneNode(true);
      clone.querySelectorAll("input,select,textarea,button").forEach((c) => c.remove());
      const t = norm(clone.innerText || clone.textContent);
      if (t) return t;
    }}
    return "";
  }};

  const getAccName = (node) => {{
    const lbl = getLabelText(node);
    if (lbl) return lbl;
    const tag = (node.tagName || "").toLowerCase();
    if (tag === "input") {{
      const t = (node.getAttribute("type") || "text").toLowerCase();
      if (t === "submit" || t === "button" || t === "reset") {{
        const v = norm(node.value);
        if (v) return v;
      }}
      const ph = norm(node.getAttribute("placeholder"));
      if (ph) return ph;
    }}
    if (tag === "textarea") {{
      const ph = norm(node.getAttribute("placeholder"));
      if (ph) return ph;
    }}
    if (tag === "img") {{
      const alt = norm(node.getAttribute("alt"));
      if (alt) return alt;
    }}
    const title = norm(node.getAttribute("title"));
    const txt = norm(node.innerText || node.textContent);
    if (txt && txt.length <= 120) return txt;
    return title || txt.slice(0, 120);
  }};

  const getTestId = (node) => {{
    for (const attr of TEST_ID_ATTRS) {{
      const val = norm(node.getAttribute(attr));
      if (val) return {{ attr, val }};
    }}
    return null;
  }};

  const role = getImplicitRole(el) || ROLE_HINT;
  const rawName = NAME_HINT || getAccName(el);
  const name = (rawName && role && rawName.toLowerCase() === role.toLowerCase()) ? "" : rawName;
  const ownTestId = getTestId(el);
  const idAttr = norm(el.getAttribute("id"));
  const nameAttr = norm(el.getAttribute("name"));
  const ariaLabelAttr = norm(el.getAttribute("aria-label"));
  const label = getLabelText(el);
  const placeholder = norm(el.getAttribute("placeholder"));
  const ownText = norm(el.innerText || el.textContent);

  const extractAnchorTexts = (anc) => {{
    const out = [];
    const seen = new Set();
    const selectors = [
      "h1,h2,h3,h4,h5,h6,[role='heading']",
      "a[href]",
      "td,[role='cell'],label,strong,b",
      "[data-testid],[data-test],[data-cy]",
      "[class*='title'],[class*='name'],[class*='heading'],[class*='label']"
    ];
    for (const sel of selectors) {{
      let nodes = [];
      try {{ nodes = Array.from(anc.querySelectorAll(sel)); }} catch (_) {{}}
      for (const n of nodes) {{
        if (n === el || (n.contains && n.contains(el))) continue;
        if (!isVisible(n)) continue;
        const t = norm(n.innerText || n.textContent);
        if (!t || t.length < 2 || t.length > 80) continue;
        if (name && t.toLowerCase() === name.toLowerCase()) continue;
        if (/^\\d+(?:\\.\\d+)?$/.test(t) || isPriceLike(t)) continue;
        if (seen.has(t)) continue;
        seen.add(t);
        out.push(t);
        if (out.length >= 6) return out;
      }}
    }}
    return out;
  }};

  // Walk REAL DOM ancestors only (never invent sibling landmarks like <main>)
  const containers = [];
  let anc = el.parentElement;
  let depth = 0;
  while (anc && anc !== document.body && anc !== document.documentElement && depth < 10) {{
    depth += 1;
    const ancTid = getTestId(anc);
    const ancRole = getImplicitRole(anc);
    const ancName = getAccName(anc);
    const anchors = extractAnchorTexts(anc);

    if (ancTid) {{
      containers.push({{ strategy: "testid", test_id: ancTid.val, test_id_attr: ancTid.attr }});
      for (const aTxt of anchors) {{
        containers.push({{ strategy: "locator_has_text", test_id: ancTid.val, test_id_attr: ancTid.attr, has_text: aTxt }});
      }}
    }}
    if (ancRole && ITEM_ROLES.has(ancRole)) {{
      for (const aTxt of anchors) {{
        containers.push({{ strategy: "role_has_text", role: ancRole, has_text: aTxt }});
      }}
    }}
    if (ancRole && LANDMARK_ROLES.has(ancRole)) {{
      if (ancName && ancName.length <= 80) {{
        containers.push({{ strategy: "role", role: ancRole, name: ancName, exact: true }});
      }} else {{
        containers.push({{ strategy: "role", role: ancRole, name: null, exact: false }});
      }}
    }}
    anc = anc.parentElement;
  }}

  return {{
    ok: true,
    role: role || null,
    name: name || null,
    own_test_id: ownTestId,
    id_attr: idAttr || null,
    name_attr: nameAttr || null,
    aria_label_attr: ariaLabelAttr || null,
    label: label || null,
    placeholder: placeholder || null,
    own_text: (ownText && ownText.length <= 80) ? ownText : null,
    containers,
  }};
}}"""


def build_playwright_live_locator_code(
    ref: str,
    role_hint: str = "",
    name_hint: str = "",
    *,
    target_locator_expr: Optional[str] = None,
) -> str:
    """Return an `async (page) => ...` Playwright function that verifies candidate locators
    directly against Playwright's OWN engine (`count() === 1` + exact DOM handle identity)."""
    meta_fn = build_dom_metadata_extractor_js(role_hint=role_hint, name_hint=name_hint)
    target_expr = target_locator_expr or f"page.locator({json.dumps('aria-ref=' + ref)})"
    return f"""async (page) => {{
  const targetLoc = {target_expr};
  let targetHandle = null;
  try {{
    targetHandle = await targetLoc.elementHandle({{ timeout: 2500 }});
  }} catch (_) {{}}
  if (!targetHandle) {{
    return JSON.stringify({{ verified_in_dom: false, error: "ref_not_found" }});
  }}
  try {{
    const meta = await targetHandle.evaluate({meta_fn});
    if (!meta || !meta.ok) {{
      return JSON.stringify({{ verified_in_dom: false, error: "non_element" }});
    }}
    const {{ role, name, own_test_id, id_attr, name_attr, aria_label_attr, label, placeholder, own_text, containers }} = meta;

    const isUniqueTarget = async (candLoc) => {{
      try {{
        if ((await candLoc.count()) !== 1) return false;
        const h = await candLoc.elementHandle({{ timeout: 1000 }});
        if (!h) return false;
        try {{
          return Boolean(await h.evaluate((a, b) => a === b, targetHandle));
        }} finally {{
          await h.dispose();
        }}
      }} catch (_) {{
        return false;
      }}
    }};

    const testIdLoc = (tidObj) => {{
      if (tidObj.attr === "data-testid") return page.getByTestId(tidObj.val);
      return page.locator(`[${{tidObj.attr}}="${{tidObj.val.replace(/"/g, '\\\\"')}}"]`);
    }};

    // 1. Direct unique getByRole(role, {{ name, exact: true }}) when control has a real accessible name
    if (role && name) {{
      const rLoc = page.getByRole(role, {{ name, exact: true }});
      if (await isUniqueTarget(rLoc)) {{
        return JSON.stringify({{
          strategy: "role",
          role,
          name,
          exact: true,
          container: null,
          test_id: own_test_id ? own_test_id.val : null,
          test_id_attr: own_test_id ? own_test_id.attr : null,
          nth: null,
          live_match_count: 1,
          verified_in_dom: true,
        }});
      }}
    }}

    // 1b. Genuinely unlabeled control (empty name or name == role): never emit {{ name: role }}!
    if (role && !name) {{
      // (a) Bare page.getByRole(role) if unique on the page
      if (await isUniqueTarget(page.getByRole(role))) {{
        return JSON.stringify({{
          strategy: "role_unlabeled",
          role,
          name: null,
          exact: false,
          container: null,
          test_id: own_test_id ? own_test_id.val : null,
          test_id_attr: own_test_id ? own_test_id.attr : null,
          nth: null,
          live_match_count: 1,
          verified_in_dom: true,
        }});
      }}
      // (b) Nearest real ancestor container + bare .getByRole(role)
      if (Array.isArray(containers)) {{
        for (const c of containers) {{
          let cLoc = null;
          if (c.strategy === "testid" && c.test_id) {{
            cLoc = testIdLoc({{ attr: c.test_id_attr || "data-testid", val: c.test_id }});
          }} else if (c.strategy === "locator_has_text" && c.test_id && c.has_text) {{
            cLoc = testIdLoc({{ attr: c.test_id_attr || "data-testid", val: c.test_id }}).filter({{ hasText: c.has_text }});
          }} else if (c.strategy === "role_has_text" && c.role && c.has_text) {{
            cLoc = page.getByRole(c.role).filter({{ hasText: c.has_text }});
          }} else if (c.strategy === "role" && c.role) {{
            cLoc = c.name ? page.getByRole(c.role, {{ name: c.name, exact: true }}) : page.getByRole(c.role);
          }}
          if (!cLoc) continue;
          if (await isUniqueTarget(cLoc.getByRole(role))) {{
            return JSON.stringify({{
              strategy: "role_unlabeled",
              role,
              name: null,
              exact: false,
              container: c,
              test_id: own_test_id ? own_test_id.val : null,
              test_id_attr: own_test_id ? own_test_id.attr : null,
              nth: null,
              live_match_count: 1,
              verified_in_dom: true,
            }});
          }}
        }}
      }}
      // (c) Unique stable form attribute ([name="..."], #id, [aria-label="..."])
      const formAttrCands = [];
      if (name_attr) formAttrCands.push(`[name="${{name_attr.replace(/"/g, '\\\\"')}}"]`);
      if (id_attr && /^[A-Za-z][A-Za-z0-9_-]{{1,63}}$/.test(id_attr)) formAttrCands.push(`#${{id_attr}}`);
      if (aria_label_attr) formAttrCands.push(`[aria-label="${{aria_label_attr.replace(/"/g, '\\\\"')}}"]`);
      for (const sel of formAttrCands) {{
        if (await isUniqueTarget(page.locator(sel))) {{
          return JSON.stringify({{
            strategy: "form_attr",
            attr_selector: sel,
            role,
            name: null,
            exact: false,
            container: null,
            nth: null,
            live_match_count: 1,
            verified_in_dom: true,
          }});
        }}
      }}
      // (d) Last resort: exact live Playwright .nth(k) on bare getByRole(role)
      const allUnlabeled = await page.getByRole(role).all();
      for (let k = 0; k < allUnlabeled.length; k++) {{
        const h = await allUnlabeled[k].elementHandle({{ timeout: 1000 }});
        if (!h) continue;
        let same = false;
        try {{ same = Boolean(await h.evaluate((a, b) => a === b, targetHandle)); }} finally {{ await h.dispose(); }}
        if (same) {{
          return JSON.stringify({{
            strategy: "role_unlabeled_nth",
            role,
            name: null,
            exact: false,
            container: null,
            nth: k,
            total_role_matches: allUnlabeled.length,
            live_match_count: 1,
            verified_in_dom: true,
          }});
        }}
      }}
    }}

    // 2. Unique stable test attribute (data-testid / data-test / data-cy)
    if (own_test_id && own_test_id.val) {{
      const tLoc = testIdLoc(own_test_id);
      if (await isUniqueTarget(tLoc)) {{
        return JSON.stringify({{
          strategy: "testid",
          test_id: own_test_id.val,
          test_id_attr: own_test_id.attr,
          role: role || null,
          name: name || null,
          container: null,
          nth: null,
          live_match_count: 1,
          verified_in_dom: true,
        }});
      }}
    }}

    // 3. Real DOM ancestor container scope + getByRole(role, {{ name, exact: true }})
    if (role && name && Array.isArray(containers)) {{
      for (const c of containers) {{
        let cLoc = null;
        if (c.strategy === "testid" && c.test_id) {{
          cLoc = testIdLoc({{ attr: c.test_id_attr || "data-testid", val: c.test_id }});
        }} else if (c.strategy === "locator_has_text" && c.test_id && c.has_text) {{
          cLoc = testIdLoc({{ attr: c.test_id_attr || "data-testid", val: c.test_id }}).filter({{ hasText: c.has_text }});
        }} else if (c.strategy === "role_has_text" && c.role && c.has_text) {{
          cLoc = page.getByRole(c.role).filter({{ hasText: c.has_text }});
        }} else if (c.strategy === "role" && c.role) {{
          cLoc = c.name ? page.getByRole(c.role, {{ name: c.name, exact: true }}) : page.getByRole(c.role);
        }}
        if (!cLoc) continue;
        const scoped = cLoc.getByRole(role, {{ name, exact: true }});
        if (await isUniqueTarget(scoped)) {{
          return JSON.stringify({{
            strategy: "role",
            role,
            name,
            exact: true,
            container: c,
            test_id: own_test_id ? own_test_id.val : null,
            test_id_attr: own_test_id ? own_test_id.attr : null,
            nth: null,
            live_match_count: 1,
            verified_in_dom: true,
          }});
        }}
      }}
    }}

    // 4. Unique getByLabel / getByPlaceholder / getByText
    if (label && await isUniqueTarget(page.getByLabel(label, {{ exact: true }}))) {{
      return JSON.stringify({{
        strategy: "label", label, role: role || null, name: label, exact: true,
        container: null, nth: null, live_match_count: 1, verified_in_dom: true,
      }});
    }}
    if (placeholder && await isUniqueTarget(page.getByPlaceholder(placeholder, {{ exact: true }}))) {{
      return JSON.stringify({{
        strategy: "placeholder", placeholder, role: role || null, name: placeholder, exact: true,
        container: null, nth: null, live_match_count: 1, verified_in_dom: true,
      }});
    }}
    if (own_text && await isUniqueTarget(page.getByText(own_text, {{ exact: true }}))) {{
      return JSON.stringify({{
        strategy: "text", text: own_text, role: role || null, name: own_text, exact: true,
        container: null, nth: null, live_match_count: 1, verified_in_dom: true,
      }});
    }}

    // 5. Last resort: exact real Playwright .nth(k) against page.getByRole(role, {{ name, exact: true }}).all()
    if (role && name) {{
      const rLoc = page.getByRole(role, {{ name, exact: true }});
      const allLocs = await rLoc.all();
      for (let k = 0; k < allLocs.length; k++) {{
        const h = await allLocs[k].elementHandle({{ timeout: 1000 }});
        if (!h) continue;
        let same = false;
        try {{
          same = Boolean(await h.evaluate((a, b) => a === b, targetHandle));
        }} finally {{
          await h.dispose();
        }}
        if (same) {{
          return JSON.stringify({{
            strategy: "role_nth",
            role,
            name,
            exact: true,
            container: null,
            nth: k,
            total_role_matches: allLocs.length,
            live_match_count: 1,
            verified_in_dom: true,
          }});
        }}
      }}
    }}

    return JSON.stringify({{
      strategy: role && name ? "role" : "unknown",
      role: role || null,
      name: name || null,
      exact: true,
      container: null,
      nth: null,
      live_match_count: 0,
      verified_in_dom: false,
    }});
  }} finally {{
    await targetHandle.dispose();
  }}
}}"""


def _parse_probe_payload(raw: Any) -> Optional[dict[str, Any]]:
    """Parse JSON object returned by Playwright MCP `browser_run_code_unsafe` / `browser_evaluate`."""
    if isinstance(raw, dict):
        return raw
    payload = str(raw or "")
    if "### Result" in payload:
        payload = payload.split("### Result", 1)[-1].split("### Ran", 1)[0].strip()
    if payload.startswith('"') and payload.endswith('"'):
        try:
            unwrapped = json.loads(payload)
            if isinstance(unwrapped, str):
                payload = unwrapped
        except Exception:
            pass
    m_json = re.search(r"\{.*\}", payload, re.S)
    if not m_json:
        return None
    try:
        parsed = json.loads(m_json.group(0))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


async def capture_live_verified_locator(
    mcp: Any,
    target: Mapping[str, Any],
    *,
    timeout_s: float = 4.0,
) -> Optional[dict[str, Any]]:
    """Capture and live-verify a Playwright locator for `target['ref']` using Playwright's own engine."""
    ref = str(target.get("ref") or "").strip()
    if not ref or not hasattr(mcp, "call_tool"):
        return None
    role_hint = str(target.get("role") or "").strip()
    name_hint = str(target.get("name") or "").strip()
    run_code = build_playwright_live_locator_code(ref, role_hint=role_hint, name_hint=name_hint)
    t0 = time.monotonic()
    parsed: Optional[dict[str, Any]] = None
    try:
        raw = await asyncio.wait_for(
            mcp.call_tool("browser_run_code_unsafe", {"code": run_code}),
            timeout=timeout_s,
        )
        parsed = _parse_probe_payload(raw)
    except Exception as exc:
        log.debug("live_locator_capture_failed", ref=ref, error=str(exc)[:160])
        return None

    if not parsed:
        return None
    parsed["capture_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
    parsed["ref"] = ref
    return parsed
