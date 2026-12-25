"""Site-agnostic unit tests for v3 Part 1+2: Real Playwright Engine Live Locator Capture.

Executes the exact `build_playwright_live_locator_code()` async (page) function inside
real headless Chromium via Node + `@playwright/test` (`playwright`), proving zero
counting drift between capture and replay.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from agents.explorer_v2.live_locator import (
    build_playwright_live_locator_code,
    capture_live_verified_locator,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_pw_live_locator(html: str, css_selector: str, role_hint: str = "", name_hint: str = "") -> dict:
    """Execute the exact `build_playwright_live_locator_code` function inside real Playwright Chromium."""
    pw_fn = build_playwright_live_locator_code(
        ref="testref",
        role_hint=role_hint,
        name_hint=name_hint,
        target_locator_expr=f"page.locator({json.dumps(css_selector)})",
    )
    driver = f"""
import {{ chromium }} from 'playwright';
const html = {json.dumps(html)};
const probe = {pw_fn};
const browser = await chromium.launch({{ headless: true }});
try {{
  const page = await browser.newPage();
  await page.setContent(html);
  const out = await probe(page);
  console.log(out);
}} finally {{
  await browser.close();
}}
"""
    res = subprocess.run(
        ["node", "--input-type=module", "-e", driver],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, f"Playwright node probe failed: {res.stderr}\n{res.stdout}"
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_identical_buttons_in_distinct_cards_and_rows_produce_unique_scoped_locators():
    """Two identically named buttons inside two different product cards or table rows
    must produce two distinct, item-scoped locators verified by real Playwright count() === 1."""
    html = """
    <html><body>
      <main>
        <div class="catalog-grid">
          <div class="product-card" data-test="catalog-item">
            <h3 class="item-title">Alpha Gadget</h3>
            <button>Add to cart</button>
          </div>
          <div class="product-card" data-test="catalog-item">
            <h3 class="item-title">Beta Widget</h3>
            <button>Add to cart</button>
          </div>
        </div>
        <table>
          <tbody>
            <tr><td>Record One</td><td><button>Edit</button></td></tr>
            <tr><td>Record Two</td><td><button>Edit</button></td></tr>
          </tbody>
        </table>
      </main>
    </body></html>
    """
    loc_a = _run_pw_live_locator(html, ".product-card:nth-of-type(1) button", role_hint="button", name_hint="Add to cart")
    loc_b = _run_pw_live_locator(html, ".product-card:nth-of-type(2) button", role_hint="button", name_hint="Add to cart")
    assert loc_a["verified_in_dom"] is True and loc_a["live_match_count"] == 1 and loc_a["nth"] is None
    assert loc_b["verified_in_dom"] is True and loc_b["live_match_count"] == 1 and loc_b["nth"] is None
    assert loc_a["container"]["has_text"] == "Alpha Gadget"
    assert loc_b["container"]["has_text"] == "Beta Widget"

    row_1 = _run_pw_live_locator(html, "tbody tr:nth-of-type(1) button", role_hint="button", name_hint="Edit")
    row_2 = _run_pw_live_locator(html, "tbody tr:nth-of-type(2) button", role_hint="button", name_hint="Edit")
    assert row_1["verified_in_dom"] is True and row_1["container"]["role"] == "row" and row_1["container"]["has_text"] == "Record One"
    assert row_2["verified_in_dom"] is True and row_2["container"]["role"] == "row" and row_2["container"]["has_text"] == "Record Two"


def test_control_inside_banner_outside_main_never_gets_main_scope():
    html = """
    <html><body>
      <header>
        <select aria-label="Sort order">
          <option value="asc">Low to High</option>
          <option value="desc">High to Low</option>
        </select>
      </header>
      <main><h1>Catalog</h1></main>
    </body></html>
    """
    loc = _run_pw_live_locator(html, "header select", role_hint="combobox", name_hint="Sort order")
    assert loc["verified_in_dom"] is True and loc["live_match_count"] == 1
    assert loc["strategy"] == "role" and loc["role"] == "combobox" and loc["name"] == "Sort order"
    assert loc["container"] is None


def test_testid_preferred_over_container_and_title_preferred_over_price():
    html = """
    <html><body>
      <div class="card" data-test="item-card">
        <h3 class="title">Alpha Pack</h3>
        <div class="pricebar">
          <span class="price">$7.99</span>
          <button data-test="add-alpha">Add to cart</button>
        </div>
      </div>
      <div class="card" data-test="item-card">
        <h3 class="title">Beta Pack</h3>
        <div class="pricebar">
          <span class="price">$9.99</span>
          <button>Add to cart</button>
        </div>
      </div>
    </body></html>
    """
    loc_tid = _run_pw_live_locator(html, "[data-test='add-alpha']", role_hint="button", name_hint="Add to cart")
    assert loc_tid["verified_in_dom"] is True and loc_tid["strategy"] == "testid" and loc_tid["test_id"] == "add-alpha"

    loc_card = _run_pw_live_locator(html, ".card:nth-of-type(2) button", role_hint="button", name_hint="Add to cart")
    assert loc_card["verified_in_dom"] is True and loc_card["container"]["has_text"] == "Beta Pack"
    assert "$9.99" not in str(loc_card["container"])


def test_duplicate_image_and_title_links_in_same_card_and_3_same_label_checkboxes_never_strict_fail():
    """1) Two links with the same accessible name inside one card (image alt link + text link)
       resolve cleanly to exact real Playwright .nth(k) (never bare ambiguous getByRole).
    2) Three checkboxes with the same label inside 3 different listitems resolve to distinct
       listitem-scoped locators with Playwright count() === 1."""
    html = """
    <html><body>
      <article class="book-card">
        <a href="/book/1"><img alt="Mountain Journey" src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==" width="20" height="20" /></a>
        <h3><a href="/book/1" title="Mountain Journey">Mountain Journey</a></h3>
      </article>
      <ul>
        <li><input type="checkbox" aria-label="Toggle item" /><label>Task Alpha</label></li>
        <li><input type="checkbox" aria-label="Toggle item" /><label>Task Beta</label></li>
        <li><input type="checkbox" aria-label="Toggle item" /><label>Task Gamma</label></li>
      </ul>
    </body></html>
    """
    title_link = _run_pw_live_locator(html, ".book-card h3 a", role_hint="link", name_hint="Mountain Journey")
    assert title_link["verified_in_dom"] is True
    assert title_link["live_match_count"] == 1
    assert title_link["strategy"] in ("text", "role_nth")

    img_link = _run_pw_live_locator(html, ".book-card > a", role_hint="link", name_hint="Mountain Journey")
    assert img_link["verified_in_dom"] is True
    assert img_link["live_match_count"] == 1
    assert img_link["strategy"] == "role_nth"
    assert img_link["nth"] == 0

    cb2 = _run_pw_live_locator(html, "ul li:nth-of-type(2) input[type='checkbox']", role_hint="checkbox", name_hint="Toggle item")
    assert cb2["verified_in_dom"] is True
    assert cb2["live_match_count"] == 1
    assert cb2["container"] is not None
    assert cb2["container"]["role"] == "listitem"
    assert cb2["container"]["has_text"] == "Task Beta"


def test_capture_live_verified_locator_parses_mcp_wrapper_and_records_overhead():
    mcp = MagicMock()
    payload = json.dumps({
        "strategy": "role",
        "role": "button",
        "name": "Submit",
        "exact": True,
        "container": None,
        "nth": None,
        "live_match_count": 1,
        "verified_in_dom": True,
    })
    mcp.call_tool = AsyncMock(return_value=f"### Result\n{json.dumps(payload)}\n### Ran Playwright code")

    res = asyncio.run(
        capture_live_verified_locator(mcp, {"ref": "e42", "role": "button", "name": "Submit"})
    )
    assert res is not None
    assert res["verified_in_dom"] is True
    assert res["live_match_count"] == 1
    assert res["ref"] == "e42"
    assert isinstance(res["capture_ms"], float)
    mcp.call_tool.assert_awaited_once()


def test_live_locator_unlabeled_select_never_emits_role_as_name():
    """Unlabeled <select id='acct' name='acct'> next to unlinked <label> must NEVER
    emit getByRole('combobox', { name: 'combobox' }) and must verify live with count === 1."""
    html = """
    <html><body>
      <form class="transfer-box">
        <div>
          <label>Choose Account</label>
          <select id="acct" name="acct">
            <option value="">-- Select --</option>
            <option value="101">Checking 101</option>
          </select>
        </div>
        <div>
          <label>Choose Currency</label>
          <select id="curr" name="curr">
            <option value="USD">USD</option>
          </select>
        </div>
      </form>
    </body></html>
    """
    sel = _run_pw_live_locator(html, "#acct", role_hint="combobox", name_hint="combobox")
    assert sel["verified_in_dom"] is True
    assert sel["live_match_count"] == 1
    assert sel.get("name") != "combobox"
    assert sel["strategy"] in ("form_attr", "role_unlabeled", "role_unlabeled_nth")
    if sel["strategy"] == "form_attr":
        assert sel["attr_selector"] in ('[name="acct"]', "#acct")


def test_live_assertion_anchors_captures_new_paragraph_never_button_or_not_css():
    """Real headless Chromium test: clicking 'Trigger notice' populates <p id='result'>Notice was accepted</p>.
    `capture_live_assertion_anchors` must capture the <p> node with live_match_count === 1,
    exact observed_text == 'Notice was accepted', NEVER matching the button and NEVER emitting `:not(`."""
    from agents.explorer_v2.live_locator import (
        build_dom_fingerprint_code,
        build_live_assertion_anchors_code,
    )

    html = """
    <html><body>
      <button id="btn" onclick="document.getElementById('result').textContent = 'Notice was accepted';">Trigger notice</button>
      <p id="result"></p>
    </body></html>
    """
    fp_code = build_dom_fingerprint_code()
    # Run inside real headless Chromium via Playwright Node driver
    probe_runner = f"""
    const {{ chromium }} = require('playwright');
    (async () => {{
      const browser = await chromium.launch({{ headless: true }});
      const page = await browser.newPage();
      await page.setContent({json.dumps(html)});
      const getFp = {fp_code};
      const beforeFp = JSON.parse(await getFp(page));
      await page.click('#btn');
      const getAnchors = {build_live_assertion_anchors_code({"url": "", "texts": ["Trigger notice"], "controls": {}}, max_anchors=12)};
      const anchorsRes = JSON.parse(await getAnchors(page));
      console.log(JSON.stringify({{ beforeFp, anchors: anchorsRes.anchors }}));
      await browser.close();
    }})();
    """
    proc = subprocess.run(
        ["node", "-e", probe_runner],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Chromium anchor probe failed: {proc.stderr}\n{proc.stdout}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    anchors = data["anchors"]
    matching = [a for a in anchors if a.get("observed_text") == "Notice was accepted"]
    assert len(matching) == 1, f"Expected exact <p> anchor 'Notice was accepted', got: {anchors}"
    anc = matching[0]
    assert anc["tag_name"] == "p"
    assert anc["is_form_control"] is False
    assert anc["live_match_count"] == 1
    vl = anc["verified_locator"]
    assert vl["verified_in_dom"] is True
    assert vl["live_match_count"] == 1
    assert ":not(" not in json.dumps(vl)
    assert anc["observed_text"] != "Trigger notice"
