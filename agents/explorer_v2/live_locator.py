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


def build_dom_fingerprint_code() -> str:
    """Build lightweight Playwright `browser_run_code_unsafe` snippet capturing visible
    content texts and interactive form-control states before an action mutates the page."""
    return """async (page) => {
  try {
    const data = await page.evaluate(() => {
      const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
      const isVis = (el) => {
        if (!el || el.nodeType !== 1) return false;
        const st = window.getComputedStyle(el);
        if (!st || st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      const texts = [];
      const seenT = new Set();
      const sel = "p,h1,h2,h3,h4,h5,h6,li,td,th,dd,dt,output,strong,em,small,code,span,div,[role='alert'],[role='status'],[aria-live]";
      for (const el of document.querySelectorAll(sel)) {
        if (texts.length >= 250) break;
        if (!isVis(el)) continue;
        if (el.closest("button,a,nav,script,style,noscript")) continue;
        const t = norm(el.innerText || el.textContent || "");
        if (!t || t.length > 220) continue;
        if (!seenT.has(t)) { seenT.add(t); texts.push(t); }
      }
      const controls = {};
      let idx = 0;
      for (const el of document.querySelectorAll("input,textarea,select")) {
        if (!isVis(el)) continue;
        const key = el.id || el.getAttribute("name") || el.getAttribute("aria-label") || (el.tagName.toLowerCase() + "_" + idx);
        idx++;
        const typ = (el.getAttribute("type") || "").toLowerCase();
        controls[key] = {
          val: typ === "password" ? (el.value ? "__MASKED__" : "") : String(el.value || ""),
          checked: (typ === "checkbox" || typ === "radio") ? Boolean(el.checked) : null,
        };
      }
      return { url: location.href, texts, controls };
    });
    return JSON.stringify(data);
  } catch (e) {
    return JSON.stringify({ url: "", texts: [], controls: {} });
  }
}"""


def build_live_assertion_anchors_code(
    before_fingerprint: Optional[Mapping[str, Any]] = None,
    *,
    max_anchors: int = 12,
) -> str:
    """Build Playwright `browser_run_code_unsafe` script that finds newly appeared or changed
    visible content nodes and mutated form controls AFTER an action settles, and live-verifies
    a unique Playwright locator (`count() === 1` + exact DOM handle identity) for each."""
    before_json = json.dumps(before_fingerprint or {"url": "", "texts": [], "controls": {}}, ensure_ascii=False)
    cap = max(1, min(int(max_anchors), 20))
    return f"""async (page) => {{
  const before = {before_json};
  const MAX_ANCHORS = {cap};
  const beforeTexts = new Set(Array.isArray(before.texts) ? before.texts : []);
  const beforeControls = (before.controls && typeof before.controls === "object") ? before.controls : {{}};

  const isUniqueHandle = async (loc, targetHandle) => {{
    try {{
      if ((await loc.count()) !== 1) return false;
      const h = await loc.elementHandle({{ timeout: 600 }});
      if (!h) return false;
      try {{
        return Boolean(await h.evaluate((a, b) => a === b, targetHandle));
      }} finally {{
        await h.dispose();
      }}
    }} catch (_e) {{
      return false;
    }}
  }};

  const testIdLoc = (tid) => {{
    if (!tid || !tid.val) return null;
    return tid.attr === "data-testid"
      ? page.getByTestId(tid.val)
      : page.locator(`[${{tid.attr}}="${{tid.val.replace(/"/g, '\\\\"')}}"]`);
  }};

  // Tag candidate nodes inside the live DOM with a temporary attribute for exact handle lookup
  const metaList = await page.evaluate((args) => {{
    const {{ beforeTextsArr, beforeControlsObj, maxN }} = args;
    const prevTexts = new Set(beforeTextsArr || []);
    const norm = (s) => String(s || "").replace(/\\s+/g, " ").trim();
    const isVis = (el) => {{
      if (!el || el.nodeType !== 1) return false;
      const st = window.getComputedStyle(el);
      if (!st || st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    }};
    const getTid = (el) => {{
      for (const attr of ["data-testid", "data-test", "data-cy"]) {{
        const v = el.getAttribute && el.getAttribute(attr);
        if (v && v.trim()) return {{ attr, val: v.trim() }};
      }}
      return null;
    }};
    const inferRole = (el) => {{
      const explicit = norm(el.getAttribute && el.getAttribute("role"));
      if (explicit) return explicit.toLowerCase();
      const tag = (el.tagName || "").toLowerCase();
      if (/^h[1-6]$/.test(tag)) return "heading";
      if (tag === "td" || tag === "th") return "cell";
      if (tag === "li") return "listitem";
      if (tag === "select") return "combobox";
      if (tag === "textarea") return "textbox";
      if (tag === "input") {{
        const t = (el.getAttribute("type") || "text").toLowerCase();
        if (t === "checkbox") return "checkbox";
        if (t === "radio") return "radio";
        if (t === "search") return "searchbox";
        if (t === "number") return "spinbutton";
        return "textbox";
      }}
      if (el.getAttribute && el.getAttribute("aria-live")) return "status";
      return "";
    }};
    const getAccName = (el) => {{
      const al = norm(el.getAttribute && el.getAttribute("aria-label"));
      if (al) return al;
      const id = el.id;
      if (id) {{
        const lbl = document.querySelector(`label[for="${{CSS.escape(id)}}"]`);
        if (lbl) return norm(lbl.innerText || lbl.textContent || "");
      }}
      const parentLbl = el.closest && el.closest("label");
      if (parentLbl) {{
        const clone = parentLbl.cloneNode(true);
        clone.querySelectorAll("input,select,textarea,button").forEach((n) => n.remove());
        const t = norm(clone.innerText || clone.textContent || "");
        if (t) return t;
      }}
      return norm(el.getAttribute && el.getAttribute("placeholder"));
    }};

    // Clear previous markers
    document.querySelectorAll("[data-qa-anchor-idx]").forEach((n) => n.removeAttribute("data-qa-anchor-idx"));

    const candidates = [];
    const seenKey = new Set();

    // 1. Mutated or populated form controls
    let ctrlIdx = 0;
    for (const el of document.querySelectorAll("input,textarea,select")) {{
      if (!isVis(el)) continue;
      const typ = (el.getAttribute("type") || "").toLowerCase();
      if (typ === "hidden" || typ === "submit" || typ === "button" || typ === "reset") continue;
      const key = el.id || el.getAttribute("name") || el.getAttribute("aria-label") || (el.tagName.toLowerCase() + "_" + ctrlIdx);
      ctrlIdx++;
      const isPw = typ === "password";
      const curVal = isPw ? (el.value ? "__MASKED__" : "") : String(el.value || "");
      const curChecked = (typ === "checkbox" || typ === "radio") ? Boolean(el.checked) : null;
      const prev = beforeControlsObj[key];
      const changed = !prev || prev.val !== curVal || prev.checked !== curChecked;
      if (!changed) continue;
      const accName = getAccName(el);
      candidates.push({{
        el,
        priority: 2,
        is_form_control: true,
        is_password: isPw,
        tag_name: el.tagName.toLowerCase(),
        role: inferRole(el),
        acc_name: accName,
        observed_text: "",
        observed_value: isPw ? null : curVal,
        observed_checked: curChecked,
        id_attr: norm(el.id),
        name_attr: norm(el.getAttribute("name")),
        aria_label: norm(el.getAttribute("aria-label")),
        own_test_id: getTid(el),
      }});
    }}

    // 2. Newly appeared / text-changed visible non-button content nodes
    const contentSel = "p,h1,h2,h3,h4,h5,h6,li,td,th,dd,dt,output,strong,em,small,code,span,div,[role='alert'],[role='status'],[aria-live]";
    for (const el of document.querySelectorAll(contentSel)) {{
      if (!isVis(el)) continue;
      if (el.closest("button,a,nav,script,style,noscript")) continue;
      const t = norm(el.innerText || el.textContent || "");
      if (!t || t.length < 2 || t.length > 220) continue;
      // Prefer leaf-ish nodes: skip containers whose child element already has the exact same text
      let hasChildSameText = false;
      for (const ch of el.children) {{
        if (isVis(ch) && norm(ch.innerText || ch.textContent || "") === t) {{
          hasChildSameText = true;
          break;
        }}
      }}
      if (hasChildSameText) continue;
      const isNew = !prevTexts.has(t);
      const role = inferRole(el);
      const isHighPri = role === "alert" || role === "status" || role === "heading" || el.tagName.toLowerCase() === "p" || el.tagName.toLowerCase() === "output" || Boolean(el.id);
      if (!isNew && !isHighPri) continue;
      const dedup = (el.id || role || el.tagName) + "|" + t;
      if (seenKey.has(dedup)) continue;
      seenKey.add(dedup);
      candidates.push({{
        el,
        priority: isNew ? (isHighPri ? 0 : 1) : 3,
        is_form_control: false,
        is_password: false,
        tag_name: el.tagName.toLowerCase(),
        role,
        acc_name: role === "heading" ? t : getAccName(el),
        observed_text: t,
        observed_value: null,
        observed_checked: null,
        id_attr: norm(el.id),
        name_attr: norm(el.getAttribute("name")),
        aria_label: norm(el.getAttribute("aria-label")),
        own_test_id: getTid(el),
      }});
    }}

    candidates.sort((a, b) => a.priority - b.priority);
    const chosen = candidates.slice(0, maxN);
    const out = [];
    for (let i = 0; i < chosen.length; i++) {{
      const c = chosen[i];
      c.el.setAttribute("data-qa-anchor-idx", String(i));
      // Collect nearest unique ancestor container hints
      const containers = [];
      let p = c.el.parentElement;
      let depth = 0;
      while (p && p !== document.body && depth < 5) {{
        const ptid = getTid(p);
        if (ptid) containers.push({{ strategy: "testid", test_id: ptid.val, test_id_attr: ptid.attr }});
        const pid = norm(p.id);
        if (pid && /^[A-Za-z][A-Za-z0-9_-]*$/.test(pid)) containers.push({{ strategy: "id", id: pid }});
        const prole = norm(p.getAttribute("role"));
        if (prole === "alert" || prole === "status" || prole === "dialog" || prole === "main") {{
          containers.push({{ strategy: "role", role: prole }});
        }}
        p = p.parentElement;
        depth++;
      }}
      out.push({{
        idx: i,
        is_form_control: c.is_form_control,
        is_password: c.is_password,
        tag_name: c.tag_name,
        role: c.role,
        acc_name: c.acc_name,
        observed_text: c.observed_text,
        observed_value: c.observed_value,
        observed_checked: c.observed_checked,
        id_attr: c.id_attr,
        name_attr: c.name_attr,
        aria_label: c.aria_label,
        own_test_id: c.own_test_id,
        containers,
      }});
    }}
    return out;
  }}, {{ beforeTextsArr: Array.from(beforeTexts), beforeControlsObj: beforeControls, maxN: MAX_ANCHORS }});

  const verifiedAnchors = [];
  for (const m of metaList) {{
    const elLoc = page.locator(`[data-qa-anchor-idx="${{m.idx}}"]`);
    const handle = await elLoc.elementHandle({{ timeout: 600 }}).catch(() => null);
    if (!handle) continue;
    let verifiedLoc = null;
    try {{
      // (a) Unique getByRole(role, {{ name, exact: true }})
      if (m.role && m.acc_name) {{
        const rLoc = page.getByRole(m.role, {{ name: m.acc_name, exact: true }});
        if (await isUniqueHandle(rLoc, handle)) {{
          verifiedLoc = {{
            strategy: "role", role: m.role, name: m.acc_name, exact: true,
            container: null, nth: null, live_match_count: 1, verified_in_dom: true,
          }};
        }}
      }}
      // (b) Unique data-testid / data-test / data-cy
      if (!verifiedLoc && m.own_test_id && m.own_test_id.val) {{
        const tLoc = testIdLoc(m.own_test_id);
        if (tLoc && await isUniqueHandle(tLoc, handle)) {{
          verifiedLoc = {{
            strategy: "testid", test_id: m.own_test_id.val, test_id_attr: m.own_test_id.attr,
            role: m.role || null, name: m.acc_name || null, container: null, nth: null,
            live_match_count: 1, verified_in_dom: true,
          }};
        }}
      }}
      // (c) Unique getByText(observed_text, {{ exact: true }}) for non-form content nodes
      if (!verifiedLoc && !m.is_form_control && m.observed_text) {{
        const txtLoc = page.getByText(m.observed_text, {{ exact: true }});
        if (await isUniqueHandle(txtLoc, handle)) {{
          verifiedLoc = {{
            strategy: "text", text: m.observed_text, role: m.role || null, name: m.observed_text, exact: true,
            container: null, nth: null, live_match_count: 1, verified_in_dom: true,
          }};
        }}
      }}
      // (d) Unique stable #id / [name="..."] / [aria-label="..."] on element itself
      if (!verifiedLoc) {{
        const attrSels = [];
        if (m.id_attr && /^[A-Za-z][A-Za-z0-9_-]*$/.test(m.id_attr)) attrSels.push(`#${{m.id_attr}}`);
        if (m.name_attr && /^[A-Za-z0-9_.-]+$/.test(m.name_attr)) attrSels.push(`[name="${{m.name_attr}}"]`);
        if (m.aria_label && !m.aria_label.includes('"')) attrSels.push(`[aria-label="${{m.aria_label}}"]`);
        for (const sel of attrSels) {{
          if (await isUniqueHandle(page.locator(sel), handle)) {{
            verifiedLoc = {{
              strategy: "form_attr", attr_selector: sel, role: m.role || null, name: m.acc_name || null,
              exact: false, container: null, nth: null, live_match_count: 1, verified_in_dom: true,
            }};
            break;
          }}
        }}
      }}
      // (e) Scoped unique container + getByText / getByRole
      if (!verifiedLoc && Array.isArray(m.containers) && m.observed_text && !m.is_form_control) {{
        for (const c of m.containers) {{
          let cLoc = null;
          let cSpec = null;
          if (c.strategy === "testid" && c.test_id) {{
            cLoc = testIdLoc({{ attr: c.test_id_attr || "data-testid", val: c.test_id }});
            cSpec = c;
          }} else if (c.strategy === "role" && c.role) {{
            cLoc = page.getByRole(c.role);
            cSpec = c;
          }}
          if (!cLoc) continue;
          const scoped = cLoc.getByText(m.observed_text, {{ exact: true }});
          if (await isUniqueHandle(scoped, handle)) {{
            verifiedLoc = {{
              strategy: "text", text: m.observed_text, role: m.role || null, name: m.observed_text, exact: true,
              container: cSpec, nth: null, live_match_count: 1, verified_in_dom: true,
            }};
            break;
          }}
        }}
      }}
    }} finally {{
      await handle.dispose();
    }}
    if (verifiedLoc) {{
      verifiedAnchors.push({{
        verified_locator: verifiedLoc,
        observed_text: m.observed_text,
        observed_value: m.observed_value,
        observed_checked: m.observed_checked,
        tag_name: m.tag_name,
        role: m.role || null,
        is_form_control: m.is_form_control,
        is_password: m.is_password,
        live_match_count: 1,
      }});
    }}
  }}

  // Clean up temporary attributes
  await page.evaluate(() => {{
    document.querySelectorAll("[data-qa-anchor-idx]").forEach((n) => n.removeAttribute("data-qa-anchor-idx"));
  }}).catch(() => null);

  return JSON.stringify({{ anchors: verifiedAnchors }});
}}"""


async def capture_before_dom_fingerprint(
    mcp: Any,
    *,
    timeout_s: float = 3.0,
) -> Optional[dict[str, Any]]:
    """Capture lightweight visible DOM texts + form control values before an action runs."""
    if not hasattr(mcp, "call_tool"):
        return None
    try:
        raw = await asyncio.wait_for(
            mcp.call_tool("browser_run_code_unsafe", {"code": build_dom_fingerprint_code()}),
            timeout=timeout_s,
        )
        return _parse_probe_payload(raw)
    except Exception as exc:
        log.debug("dom_fingerprint_capture_failed", error=str(exc)[:160])
        return None


async def capture_live_assertion_anchors(
    mcp: Any,
    before_fingerprint: Optional[Mapping[str, Any]] = None,
    *,
    max_anchors: int = 12,
    timeout_s: float = 4.5,
) -> list[dict[str, Any]]:
    """Capture and live-verify Playwright assertion anchors in Chrome right after an action settles."""
    if not hasattr(mcp, "call_tool"):
        return []
    t0 = time.monotonic()
    try:
        code = build_live_assertion_anchors_code(before_fingerprint, max_anchors=max_anchors)
        raw = await asyncio.wait_for(
            mcp.call_tool("browser_run_code_unsafe", {"code": code}),
            timeout=timeout_s,
        )
        parsed = _parse_probe_payload(raw)
        anchors = parsed.get("anchors") if isinstance(parsed, dict) else None
        if isinstance(anchors, list):
            log.debug("live_assertion_anchors_captured", count=len(anchors), elapsed_ms=round((time.monotonic() - t0) * 1000.0, 1))
            return [a for a in anchors if isinstance(a, dict)]
    except Exception as exc:
        log.debug("live_assertion_anchors_capture_failed", error=str(exc)[:160])
    return []
