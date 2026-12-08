import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.execution_evidence import read_execution_results
from utils.assertion_policy import inspect_assertions, inspect_outcome_assertion_coverage
from utils.ir_compiler import compile_trace_to_test_plan_ir, emit_test_plan_to_files


GOLDEN_TRACES_DIR = Path(__file__).resolve().parent / "fixtures" / "golden_traces"

SITE_02_TRACE = GOLDEN_TRACES_DIR / "site_02_dropdown_workflow_trace.json"
SITE_08_TRACE = GOLDEN_TRACES_DIR / "site_08_examples_playground_workflow_trace.json"
SITE_16_TRACE = GOLDEN_TRACES_DIR / "site_16_example_inventory_workflow_trace.json"


def _run_ast_validator(spec_path: Path, page_path: Path, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["node", str(REPO_ROOT / "validators" / "ast_validator.js"), str(spec_path), str(page_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )


def _compile_and_emit(tmp_path: Path, module_name: str, class_name: str, test_title: str, trace: dict, base_url: str) -> str:
    outcomes = trace.get("outcome_tracker", {}).get("outcomes", [])
    ir = compile_trace_to_test_plan_ir(
        module_name=module_name,
        class_name=class_name,
        test_title=test_title,
        compact_trace=trace,
        workflow_outcomes=outcomes,
        base_url=base_url,
    )
    pom_path = tmp_path / f"{class_name}.ts"
    spec_path = tmp_path / f"{class_name}.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    return spec_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# LAYER A: Downstream Gates (AST Rules 8 & 12, Execution Evidence, Assertion Policy)
# ---------------------------------------------------------------------------


def test_ast_rule8_exempts_base_url_and_env_email_fallbacks(tmp_path: Path):
    pages_dir = tmp_path / "pages"
    tests_dir = tmp_path / "tests"
    pages_dir.mkdir()
    tests_dir.mkdir()
    page_file = pages_dir / "contactPage.ts"
    spec_file = tests_dir / "contact.spec.ts"
    page_file.write_text(
        """import { Page, Locator } from '@playwright/test';
export class ContactPage {
  readonly page: Page;
  readonly emailInput: Locator;
  constructor(page: Page) {
    this.page = page;
    this.emailInput = page.getByLabel('Email');
  }
  async fillEmail(email: string) {
    await this.emailInput.fill(email);
  }
}
""",
        encoding="utf-8",
    )
    spec_file.write_text(
        """import { expect, test } from '@playwright/test';
import { ContactPage } from '../pages/contactPage';
test('FR-1: create contact', async ({ page }) => {
  const contactPage = new ContactPage(page);
  await page.goto(process.env.BASE_URL || 'https://marmelab.com/atomic-crm-demo/');
  await contactPage.fillEmail(process.env.TEST_EMAIL || 'aarav.rao@example.com');
  // [PROVENANCE: EXPLICIT_INTENT] O1: verify contact email
  await expect(contactPage.emailInput).toHaveValue(process.env.TEST_EMAIL || 'aarav.rao@example.com');
});
""",
        encoding="utf-8",
    )
    res = _run_ast_validator(spec_file, page_file)
    combined = res.stdout + "\n" + res.stderr
    assert "[Rule 8:" not in combined, f"Rule 8 falsely rejected env fallback:\n{combined}"


def test_ast_rule12_passes_with_nth_disambiguation(tmp_path: Path):
    pages_dir = tmp_path / "pages"
    tests_dir = tmp_path / "tests"
    pages_dir.mkdir()
    tests_dir.mkdir()
    page_file = pages_dir / "todomvcPage.ts"
    spec_file = tests_dir / "todomvc.spec.ts"
    page_file.write_text(
        """import { Page, Locator } from '@playwright/test';
export class TodomvcPage {
  readonly page: Page;
  readonly toggleTodoCheckbox: Locator;
  constructor(page: Page) {
    this.page = page;
    this.toggleTodoCheckbox = page.getByRole('checkbox', { name: 'Toggle Todo' }).nth(0);
  }
}
""",
        encoding="utf-8",
    )
    spec_file.write_text(
        """import { expect, test } from '@playwright/test';
import { TodomvcPage } from '../pages/todomvcPage';
test('FR-1: toggle todo', async ({ page }) => {
  const todomvcPage = new TodomvcPage(page);
  await page.goto(process.env.BASE_URL || 'https://demo.playwright.dev/todomvc/');
  // [PROVENANCE: EXPLICIT_INTENT] O1: verify checkbox toggled
  await expect(todomvcPage.toggleTodoCheckbox).toBeChecked();
});
""",
        encoding="utf-8",
    )
    res = _run_ast_validator(
        spec_file,
        page_file,
        env_extra={"QA_DUPLICATE_ROLES": json.dumps(["checkbox:toggle todo"])},
    )
    combined = res.stdout + "\n" + res.stderr
    assert "[Rule 12:" not in combined, f"Rule 12 failed even with .nth(0):\n{combined}"


def test_execution_evidence_surfaces_real_value_error(tmp_path: Path):
    spec_file = tmp_path / "sample.spec.ts"
    spec_file.write_text("test('a', async () => {});\n", encoding="utf-8")
    report_file = tmp_path / "evidence.json"
    report_file.write_text(
        json.dumps(
            {
                "version": 1,
                "run_id": "wrong_run_id",
                "runner_status": "failed",
                "runner_errors": 0,
                "planned": [],
                "manifests": {},
                "source_closures": {},
                "tests": [],
            }
        ),
        encoding="utf-8",
    )
    res = read_execution_results(report_file, spec_file, run_id="expected_run_id", runner_exit=1)
    assert res.runner_error is not None
    assert "Stale run ID" in res.runner_error, f"Expected real error message, got: {res.runner_error!r}"


def test_assertion_policy_accepts_negated_web_first_assertions_for_o1():
    source = """import { expect, test } from '@playwright/test';
test('O1: verify counter and dialog', async ({ page }) => {
  const counter = page.getByTestId('counter');
  const dialog = page.getByRole('dialog');
  // [PROVENANCE: EXPLICIT_INTENT] O1: verify counter changed from 0
  await expect(counter).not.toHaveText('0');
  // [PROVENANCE: EXPLICIT_INTENT] O1: verify dialog closed
  await expect(dialog).not.toBeVisible();
});
"""
    manifest = inspect_assertions(source)
    outcomes = [{"outcome_id": "O1", "requested": "Counter updates and dialog closes", "assertion_required": True}]
    cov = inspect_outcome_assertion_coverage(source, outcomes, manifest)
    assert cov["passed"] is True, f"Coverage failed: {cov}"


# ---------------------------------------------------------------------------
# LAYER B: Golden Replay Against Real FlowExplorer Traces (Sites 02, 08, 16)
# ---------------------------------------------------------------------------


def test_golden_replay_site02_dropdown_emits_to_have_value(tmp_path: Path):
    assert SITE_02_TRACE.exists(), f"Missing golden trace: {SITE_02_TRACE}"
    trace = json.loads(SITE_02_TRACE.read_text(encoding="utf-8"))
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://the-internet.herokuapp.com/dropdown",
        class_name="DropdownPage",
        test_title='FR-WORKFLOW-SITE02: Select "Option 2" from the dropdown list and verify "Option 2" is selected.',
        trace=trace,
        base_url="https://the-internet.herokuapp.com/dropdown",
    )
    assert "toHaveValue" in spec_code, f"Expected toHaveValue in Site 02 spec:\n{spec_code}"
    assert "option2Option" not in spec_code, f"Should not assert option2Option.toBeVisible():\n{spec_code}"
    assert "[PROVENANCE: EXPLICIT_INTENT] O1:" in spec_code, f"Missing EXPLICIT_INTENT O1 tag:\n{spec_code}"


def test_golden_replay_site08_dialog_close_emits_not_to_be_visible(tmp_path: Path):
    assert SITE_08_TRACE.exists(), f"Missing golden trace: {SITE_08_TRACE}"
    trace = json.loads(SITE_08_TRACE.read_text(encoding="utf-8"))
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://ui.shadcn.com/examples/playground",
        class_name="ExamplesPlaygroundPage",
        test_title='FR-WORKFLOW-SITE08: Click the "View code" button, verify the code dialog opens, then press Escape and verify the dialog closes.',
        trace=trace,
        base_url="https://ui.shadcn.com/examples/playground",
    )
    assert ".not.toBeVisible()" in spec_code, f"Expected .not.toBeVisible() in Site 08 spec:\n{spec_code}"
    assert "closeButton).toBeVisible()" not in spec_code, f"Vacuous closeButton.toBeVisible() emitted:\n{spec_code}"
    assert "[PROVENANCE: EXPLICIT_INTENT] O1:" in spec_code, f"Missing EXPLICIT_INTENT O1 tag:\n{spec_code}"


def test_golden_replay_site16_ag_grid_emits_explicit_intent_o1(tmp_path: Path):
    assert SITE_16_TRACE.exists(), f"Missing golden trace: {SITE_16_TRACE}"
    trace = json.loads(SITE_16_TRACE.read_text(encoding="utf-8"))
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://www.ag-grid.com/example-inventory/",
        class_name="ExampleInventoryPage",
        test_title='FR-WORKFLOW-SITE16: Filter the inventory grid by clicking the "Out of Stock" status filter and verify the displayed product rows update to show out-of-stock items.',
        trace=trace,
        base_url="https://www.ag-grid.com/example-inventory/",
    )
    assert "not.toHaveText" in spec_code, f"Expected not.toHaveText in Site 16 spec:\n{spec_code}"
    assert "[PROVENANCE: EXPLICIT_INTENT] O1:" in spec_code, f"Expected EXPLICIT_INTENT O1 provenance:\n{spec_code}"
    manifest = inspect_assertions(spec_code)
    outcomes = trace.get("outcome_tracker", {}).get("outcomes", [])
    cov = inspect_outcome_assertion_coverage(spec_code, outcomes, manifest)
    assert cov["passed"] is True, f"Outcome coverage failed on Site 16 spec: {cov}\n{spec_code}"


def test_compiler_suppresses_crud_readback_on_login_form(tmp_path: Path):
    login_trace = {
        "status": "observed",
        "actions": [
            {
                "sequence": 0,
                "action": {"action": "fill", "text": "standard_user", "intent_quote": "Log in with username standard_user", "outcome_ids": ["O1"]},
                "target": {"id": "1", "ref": "e1", "role": "textbox", "name": "Username", "observed_count": "1", "observed_index": "0"},
            },
            {
                "sequence": 1,
                "action": {"action": "fill", "text": "secret_sauce", "intent_quote": "Enter password", "outcome_ids": ["O1"]},
                "target": {"id": "2", "ref": "e2", "role": "textbox", "name": "Password", "observed_count": "1", "observed_index": "0"},
            },
            {
                "sequence": 2,
                "action": {"action": "click", "intent_quote": "Click Login", "outcome_ids": ["O1"]},
                "target": {"id": "3", "ref": "e3", "role": "button", "name": "Login", "observed_count": "1", "observed_index": "0"},
            },
        ],
        "snapshots": {
            "initial https://www.saucedemo.com/": "### Snapshot\n```yaml\n- textbox \"Username\" [ref=e1]\n- textbox \"Password\" [ref=e2]\n- button \"Login\" [ref=e3]\n```",
            "decision 1: https://www.saucedemo.com/inventory.html": "### Snapshot\n```yaml\n- heading \"Products\" [ref=e10]\n```",
        },
        "outcome_tracker": {
            "outcomes": [{"outcome_id": "O1", "requested": "Log in and verify inventory page", "assertion_required": True}]
        },
    }
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://www.saucedemo.com",
        class_name="HomePage",
        test_title="FR-LOGIN-05: Log in with username standard_user and password secret_sauce and verify Products is visible.",
        trace=login_trace,
        base_url="https://www.saucedemo.com/",
    )
    assert "readbackUsernameTextbox" not in spec_code, (
        f"Should not emit CRUD readback on login form:\n{spec_code}"
    )


# ---------------------------------------------------------------------------
# LAYER C: FlowExplorer Sensors (Workspace Upload, Frame Handle, browser_drag)
# ---------------------------------------------------------------------------


def test_flow_explorer_stages_uploads_inside_workspace_root():
    from agents.flow_explorer import FlowExplorer

    staged = FlowExplorer._stage_temp_upload_file("txt")
    try:
        resolved = Path(staged).resolve()
        assert REPO_ROOT.resolve() in resolved.parents, (
            f"Upload file must be staged inside workspace root {REPO_ROOT}, got {resolved}"
        )
        assert ".playwright-mcp" in resolved.parts, f"Expected .playwright-mcp staging dir, got {resolved}"
    finally:
        if Path(staged).exists():
            Path(staged).unlink(missing_ok=True)


def test_flow_explorer_has_browser_drag_dispatch_and_no_synthetic_iframe_eval():
    src = (REPO_ROOT / "agents" / "flow_explorer.py").read_text(encoding="utf-8")
    assert "browser_drag" in src, "FlowExplorer must wire MCP browser_drag dispatch"
    assert "startswith((\"iframe:\"" in src or "startswith(('iframe:'" in src, (
        "FlowExplorer must guard against passing synthetic 'iframe:' refs to MCP tools"
    )


# ---------------------------------------------------------------------------
# FOCUSED FIX PASS: 3 EVERYDAY-WEB BUGS (GOLDEN REPLAY FROM STEP 3 TRACES)
# ---------------------------------------------------------------------------

STEP3_SITE_02_TRACE = GOLDEN_TRACES_DIR / "step3_site_02_dropdown_workflow_trace.json"
STEP3_SITE_05_TRACE = GOLDEN_TRACES_DIR / "step3_site_05_home_workflow_trace.json"
STEP3_SITE_06_TRACE = GOLDEN_TRACES_DIR / "step3_site_06_companies_workflow_trace.json"
STEP3_SITE_20_TRACE = GOLDEN_TRACES_DIR / "step3_site_20_atomic_crm_demo_workflow_trace.json"


def test_bug1_saucedemo_step3_trace_promotes_nav_url_or_cart_badge(tmp_path: Path):
    assert STEP3_SITE_05_TRACE.exists(), f"Missing Step 3 trace: {STEP3_SITE_05_TRACE}"
    trace = json.loads(STEP3_SITE_05_TRACE.read_text(encoding="utf-8"))
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://www.saucedemo.com",
        class_name="HomePage",
        test_title='FR-WORKFLOW-SITE05: Log in with username "standard_user" and password "secret_sauce", add "Sauce Labs Backpack" to the cart, and verify the cart badge shows 1.',
        trace=trace,
        base_url="https://www.saucedemo.com/",
    )
    assert "toHaveURL(/\\//i)" not in spec_code, f"Vacuous root URL regex emitted:\n{spec_code}"
    assert "inventory" in spec_code.lower() or "toBeVisible()" in spec_code, (
        f"Expected real destination URL or newly appeared badge assertion:\n{spec_code}"
    )


def test_bug1_yc_step3_trace_prefers_not_to_have_text_over_to_be_visible(tmp_path: Path):
    assert STEP3_SITE_06_TRACE.exists(), f"Missing Step 3 trace: {STEP3_SITE_06_TRACE}"
    trace = json.loads(STEP3_SITE_06_TRACE.read_text(encoding="utf-8"))
    # Inject a non-interactive result counter text delta (since interactive checkboxes are excluded by Rule 1)
    snaps = trace.get("snapshots", {})
    keys = list(snaps.keys())
    trace.pop("initial_snapshot", None)
    if len(keys) >= 2:
        snaps[keys[0]] = "- main:\n  - text: Showing 40 of 6408 companies\n  - checkbox \"Fintech672\"\n"
        snaps[keys[-1]] = "- main:\n  - text: Showing 12 of 12 companies\n  - checkbox \"Fintech672\" [checked]\n"
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://www.ycombinator.com/companies",
        class_name="CompaniesPage",
        test_title='FR-WORKFLOW-SITE06: Check the "Fintech" checkbox under Industry and the "South Asia" checkbox under HQ Region, then verify that the filtered company count and results update.',
        trace=trace,
        base_url="https://www.ycombinator.com/companies",
    )
    assert "not.toHaveText" in spec_code, f"Dynamic counter should prefer not.toHaveText(before_text):\n{spec_code}"


def test_bug2_unlabeled_native_combobox_emits_bare_get_by_role_not_fake_text(tmp_path: Path):
    assert STEP3_SITE_02_TRACE.exists(), f"Missing Step 3 trace: {STEP3_SITE_02_TRACE}"
    trace = json.loads(STEP3_SITE_02_TRACE.read_text(encoding="utf-8"))
    outcomes = trace.get("outcome_tracker", {}).get("outcomes", [])
    ir = compile_trace_to_test_plan_ir(
        module_name="https://the-internet.herokuapp.com/dropdown",
        class_name="DropdownPage",
        test_title='FR-WORKFLOW-SITE02: Select "Option 2" from the dropdown list and verify "Option 2" is selected.',
        compact_trace=trace,
        workflow_outcomes=outcomes,
        base_url="https://the-internet.herokuapp.com/dropdown",
    )
    pom_path = tmp_path / "DropdownPage.ts"
    spec_path = tmp_path / "DropdownPage.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    pom_code = pom_path.read_text(encoding="utf-8")
    spec_code = spec_path.read_text(encoding="utf-8")
    assert 'getByRole("combobox")' in pom_code, f"Expected bare getByRole(\"combobox\") in POM:\n{pom_code}"
    assert 'getByText("combobox1Combobox"' not in pom_code, f"Fake combobox text emitted:\n{pom_code}"
    assert 'toHaveValue("2")' in spec_code, f"Expected toHaveValue(\"2\") in spec:\n{spec_code}"


def test_bug3_atomic_crm_step3_trace_passes_ast_rule8(tmp_path: Path):
    assert STEP3_SITE_20_TRACE.exists(), f"Missing Step 3 trace: {STEP3_SITE_20_TRACE}"
    trace = json.loads(STEP3_SITE_20_TRACE.read_text(encoding="utf-8"))
    outcomes = trace.get("outcome_tracker", {}).get("outcomes", [])
    ir = compile_trace_to_test_plan_ir(
        module_name="https://marmelab.com/atomic-crm-demo",
        class_name="AtomicCrmDemoPage",
        test_title='FR-WORKFLOW-SITE20: Open Contacts, create a new contact Aarav Rao, and verify Aarav Rao appears.',
        compact_trace=trace,
        workflow_outcomes=outcomes,
        base_url="https://marmelab.com/atomic-crm-demo/",
    )
    pages_dir = tmp_path / "pages"
    tests_dir = tmp_path / "tests"
    pages_dir.mkdir()
    tests_dir.mkdir()
    pom_path = pages_dir / "atomic_crm_demoPage.ts"
    spec_path = tests_dir / "atomic_crm_demo.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    res = _run_ast_validator(spec_path, pom_path)
    combined = res.stdout + "\n" + res.stderr
    assert "[Rule 8:" not in combined, f"Rule 8 blocked compiler-emitted form email:\n{combined}"


# ---------------------------------------------------------------------------
# FINAL POLISH PASS: EVERYDAY-WEB GOLDEN REPLAY TESTS
# ---------------------------------------------------------------------------

EW_FLOW1_TRACE = GOLDEN_TRACES_DIR / "ew_flow1_companies_workflow_trace.json"
EW_FLOW2_TRACE = GOLDEN_TRACES_DIR / "ew_flow2_home_workflow_trace.json"
EW_FLOW5_TRACE = GOLDEN_TRACES_DIR / "ew_flow5_atomic_crm_demo_workflow_trace.json"


def test_polish_flow1_yc_excludes_checkbox_from_changed_text_deltas(tmp_path: Path):
    assert EW_FLOW1_TRACE.exists(), f"Missing trace: {EW_FLOW1_TRACE}"
    trace = json.loads(EW_FLOW1_TRACE.read_text(encoding="utf-8"))
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://www.ycombinator.com/companies",
        class_name="CompaniesPage",
        test_title='FR-WORKFLOW-EW1: Check the "Fintech" checkbox under Industry and the "South Asia" checkbox under HQ Region, then verify that the filtered company count and results update.',
        trace=trace,
        base_url="https://www.ycombinator.com/companies",
    )
    assert "All batches6408" not in spec_code, f"Interactive checkbox leaked into not.toHaveText:\n{spec_code}"
    assert "companiesPage.checkbox" not in spec_code, f"Interactive checkbox locator used for assertion:\n{spec_code}"


def test_polish_flow2_saucedemo_promotes_cart_badge_over_url_only(tmp_path: Path):
    assert EW_FLOW2_TRACE.exists(), f"Missing trace: {EW_FLOW2_TRACE}"
    trace = json.loads(EW_FLOW2_TRACE.read_text(encoding="utf-8"))
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://www.saucedemo.com",
        class_name="HomePage",
        test_title='FR-WORKFLOW-EW2: Log in with username "standard_user" and password "secret_sauce", add "Sauce Labs Backpack" to the cart, and verify the cart badge shows 1.',
        trace=trace,
        base_url="https://www.saucedemo.com",
    )
    assert "cart1Items" in spec_code or "toBeVisible()" in spec_code, (
        f"Expected newly appeared cart badge DOM assertion:\n{spec_code}"
    )
    manifest = inspect_assertions(spec_code)
    outcomes = trace.get("outcome_tracker", {}).get("outcomes", [])
    cov = inspect_outcome_assertion_coverage(spec_code, outcomes, manifest)
    assert cov["passed"] is True, f"Outcome coverage failed on Flow 2: {cov}\n{spec_code}"


def test_polish_flow5_atomic_crm_emits_to_contain_text_for_identity_o1(tmp_path: Path):
    assert EW_FLOW5_TRACE.exists(), f"Missing trace: {EW_FLOW5_TRACE}"
    trace = json.loads(EW_FLOW5_TRACE.read_text(encoding="utf-8"))
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://marmelab.com/atomic-crm-demo/",
        class_name="AtomicCrmDemoPage",
        test_title='FR-WORKFLOW-EW5: Open Contacts, click to create a new contact, enter first name "Aarav", last name "Rao", and email "aarav.rao@example.com", save the form, and verify "Aarav Rao" appears in the contacts list.',
        trace=trace,
        base_url="https://marmelab.com/atomic-crm-demo/",
    )
    assert "toContainText" in spec_code or "toHaveText" in spec_code, (
        f"Expected value/text assertion for identity outcome:\n{spec_code}"
    )
    manifest = inspect_assertions(spec_code)
    outcomes = trace.get("outcome_tracker", {}).get("outcomes", [])
    cov = inspect_outcome_assertion_coverage(spec_code, outcomes, manifest)
    assert cov["passed"] is True, f"Outcome coverage failed on Flow 5: {cov}\n{spec_code}"


def test_ts_emitter_converts_env_placeholders_and_passes_ast_rule8(tmp_path: Path):
    assert EW_FLOW2_TRACE.exists(), f"Missing trace: {EW_FLOW2_TRACE}"
    trace = json.loads(EW_FLOW2_TRACE.read_text(encoding="utf-8"))
    outcomes = trace.get("outcome_tracker", {}).get("outcomes", [])
    ir = compile_trace_to_test_plan_ir(
        module_name="https://www.saucedemo.com",
        class_name="HomePage",
        test_title='FR-WORKFLOW-ENV: Log in and add item to cart.',
        compact_trace=trace,
        workflow_outcomes=outcomes,
        base_url="https://www.saucedemo.com",
    )
    from utils.base_pom_templates import BASE_COMPONENT_TS, BASE_PAGE_TS
    from utils.failure_observation_codegen import QUERY_SOURCE

    pages_dir = tmp_path / "pages"
    tests_dir = tmp_path / "tests"
    pages_dir.mkdir()
    tests_dir.mkdir()
    (pages_dir / "_qa").mkdir(parents=True, exist_ok=True)
    (pages_dir / "_qa" / "query_evidence.ts").write_bytes(QUERY_SOURCE.read_bytes())
    (pages_dir / "BaseComponent.ts").write_text(BASE_COMPONENT_TS, encoding="utf-8")
    (pages_dir / "BasePage.ts").write_text(BASE_PAGE_TS, encoding="utf-8")
    pom_path = pages_dir / "HomePage.ts"
    spec_path = tests_dir / "home.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    pom_code = pom_path.read_text(encoding="utf-8")
    assert 'process.env.TEST_USERNAME || ""' in pom_code, f"Missing process.env.TEST_USERNAME fallback:\n{pom_code}"
    assert 'process.env.TEST_PASSWORD || ""' in pom_code, f"Missing process.env.TEST_PASSWORD fallback:\n{pom_code}"
    assert "${ENV:" not in pom_code, f"Raw ${{ENV:...}} placeholder leaked into POM:\n{pom_code}"
    res = _run_ast_validator(spec_path, pom_path)
    combined = res.stdout + "\n" + res.stderr
    assert "[Rule 8:" not in combined, f"Rule 8 blocked process.env fallback:\n{combined}"


EW_V3_FLOW1_TRACE = GOLDEN_TRACES_DIR / "ew_v3_flow1_companies_workflow_trace.json"


def test_preexisting_counter_emits_not_to_have_text_instead_of_to_be_visible(tmp_path: Path):
    assert EW_V3_FLOW1_TRACE.exists(), f"Missing v3 Flow 1 trace: {EW_V3_FLOW1_TRACE}"
    trace = json.loads(EW_V3_FLOW1_TRACE.read_text(encoding="utf-8"))
    spec_code = _compile_and_emit(
        tmp_path,
        module_name="https://www.ycombinator.com/companies",
        class_name="CompaniesPage",
        test_title='FR-WORKFLOW-V3-FLOW1: Check the "Fintech" checkbox under Industry and the "South Asia" checkbox under HQ Region, then verify that the filtered company count and results update.',
        trace=trace,
        base_url="https://www.ycombinator.com/companies",
    )
    assert ".not.toHaveText(" in spec_code, f"Pre-existing counter must emit .not.toHaveText(...):\n{spec_code}"
    assert "toBeVisible()" not in spec_code, f"Pre-existing counter must not emit vacuous toBeVisible():\n{spec_code}"


PRACTICE_CART_TRACE = GOLDEN_TRACES_DIR / "practice_cart_home_workflow_trace.json"


def test_child_delta_ancestor_rollup_emits_to_contain_text_and_passes_ast(tmp_path: Path):
    assert PRACTICE_CART_TRACE.exists(), f"Missing trace: {PRACTICE_CART_TRACE}"
    trace = json.loads(PRACTICE_CART_TRACE.read_text(encoding="utf-8"))
    outcomes = trace.get("outcome_tracker", {}).get("outcomes", [])
    ir = compile_trace_to_test_plan_ir(
        module_name="https://practicesoftwaretesting.com",
        class_name="PracticeHomePage",
        test_title='FR-WORKFLOW-ROLLUP: Search for "Pliers", open the first matching product, click "Add to cart", and verify the cart badge updates to 1.',
        compact_trace=trace,
        workflow_outcomes=outcomes,
        base_url="https://practicesoftwaretesting.com",
    )
    from utils.base_pom_templates import BASE_COMPONENT_TS, BASE_PAGE_TS
    from utils.failure_observation_codegen import QUERY_SOURCE

    pages_dir = tmp_path / "pages"
    tests_dir = tmp_path / "tests"
    pages_dir.mkdir()
    tests_dir.mkdir()
    (pages_dir / "_qa").mkdir(parents=True, exist_ok=True)
    (pages_dir / "_qa" / "query_evidence.ts").write_bytes(QUERY_SOURCE.read_bytes())
    (pages_dir / "BaseComponent.ts").write_text(BASE_COMPONENT_TS, encoding="utf-8")
    (pages_dir / "BasePage.ts").write_text(BASE_PAGE_TS, encoding="utf-8")
    pom_path = pages_dir / "PracticeHomePage.ts"
    spec_path = tests_dir / "home.spec.ts"
    emit_test_plan_to_files(ir, str(pom_path), str(spec_path))
    spec_code = spec_path.read_text(encoding="utf-8")
    assert 'toContainText("1")' in spec_code, f"Expected .toContainText('1') on ancestor link:\n{spec_code}"
    assert "[PROVENANCE: EXPLICIT_INTENT]" in spec_code, f"Expected EXPLICIT_INTENT provenance for O1:\n{spec_code}"

    # Verify explicit-intent O1 coverage in IR
    o1_assertions = [
        s.assertion for s in ir.spec_flow
        if s.assertion and s.assertion.obligation_id == "O1" and s.assertion.provenance.value == "EXPLICIT_INTENT"
    ]
    assert o1_assertions, f"Expected O1 EXPLICIT_INTENT assertion in IR: {ir.spec_flow}"

    # Verify ast_validator.js passes (Mode B: <pom_path> <spec_path>)
    res = _run_ast_validator(pom_path, spec_path)
    assert res.returncode == 0, f"ast_validator.js failed:\n{res.stdout}\n{res.stderr}"


def test_cursor_detection_js_wrapped_returns_list_not_undefined():
    from utils.ax_snapshot_engine import CURSOR_DETECTION_JS

    wrapped = f"() => ({CURSOR_DETECTION_JS.strip()})(document.body)"
    js_runner = (
        "const document = { body: { querySelectorAll: () => [] } };\n"
        f"const fn = {wrapped};\n"
        "const out = fn();\n"
        "if (!Array.isArray(out)) { console.error('Expected array, got:', typeof out); process.exit(2); }\n"
        "console.log(JSON.stringify(out));\n"
    )
    res = subprocess.run(["node", "-e", js_runner], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"JS probe failed: {res.stderr}"
    assert res.stdout.strip() == "[]"


def test_compiler_trace_divergence_surfaces_real_verdict_error(tmp_path: Path, monkeypatch):
    import types
    import main_v5

    from utils.naming import get_module_slug
    run_dir = tmp_path / "run_div"
    (run_dir / "handoffs").mkdir(parents=True, exist_ok=True)
    slug = get_module_slug("https://example.com")
    (run_dir / "handoffs" / f"{slug}_workflow_trace.json").write_text(
        json.dumps({"actions": [{"action": "click", "target": {"name": "Go"}}]}),
        encoding="utf-8",
    )
    (run_dir / "verdict.json").write_text(
        json.dumps({
            "run_id": "run_div",
            "exit_code": 2,
            "outcomes_by_suite": {
                "core": [{"check_id": "https://example.com", "error_log": "Required checks lack attested behavioral assertions"}]
            },
        }),
        encoding="utf-8",
    )

    logged = []
    monkeypatch.setattr(main_v5.log, "error", lambda event, **kw: logged.append((event, kw)))

    orch = main_v5.PipelineOrchestratorV5.__new__(main_v5.PipelineOrchestratorV5)
    orch.run_artifacts = run_dir
    dummy_result = types.SimpleNamespace(evidence_paths=[], runner_error=None, failures=[], stderr="")
    orch._check_compiler_trace_divergence("core", "https://example.com", types.SimpleNamespace(), dummy_result)

    assert len(logged) == 1
    ev, kw = logged[0]
    assert ev == "COMPILER_TRACE_DIVERGENCE"
    assert "Required checks lack attested behavioral assertions" in kw["reason"]
    assert "Unknown failure" not in kw["reason"]


def test_gap_trace_contract_raises_exploration_incomplete(tmp_path: Path):
    import inspect
    import agents.surgeon_unified as su

    src = inspect.getsource(su)
    assert "EXPLORATION_INCOMPLETE" in src
    assert 'trace_status == "gap"' in src


def test_unified_brain_decision_schema_and_navigate_back():
    from schemas import WorkflowActionDecision, WorkflowActionPlan

    dec = WorkflowActionDecision(
        action="navigate_back",
        evaluation_previous_goal="failed",
        memory="Visited item A, button disabled; going back to pick item B.",
        goal_achieved=False,
        reason="Dead-end disabled control; backtracking.",
    )
    plan = WorkflowActionPlan(**dec.model_dump())
    assert plan.action == "navigate_back"
    assert plan.evaluation_previous_goal == "failed"
    assert "item A" in plan.memory
    assert plan.goal_achieved is False


def test_flow_explorer_surfaces_disabled_and_uses_n_stalls_gap():
    import inspect
    import agents.flow_explorer as fe

    src = inspect.getsource(fe)
    assert "workflow_repeated_action_graceful_stop" not in src
    assert "workflow_stall_gap_exit" in src
    assert "browser_navigate_back" in src
    assert "not target.get(\"disabled\")" in src or "not target.get('disabled')" in src
    assert "if target.get(\"disabled\"):" in src


def test_execution_evidence_surfaces_playwright_json_error(tmp_path: Path):
    from engine.execution_evidence import read_execution_results
    from utils.assertion_policy import inspect_assertions
    from utils.source_integrity import inspect_source_closure

    spec_path = tmp_path / "home.spec.ts"
    spec_src = "import { test } from '@playwright/test';\ntest('flow', async () => {});\n"
    spec_path.write_text(spec_src, encoding="utf-8")
    target = str(spec_path.resolve())
    manifest = inspect_assertions(spec_path.read_bytes().decode("utf-8"))
    line = manifest["tests"][0]["line"]
    closure = {"files": inspect_source_closure(spec_path)}

    ev_path = tmp_path / "evidence.json"
    ev_path.write_text(
        json.dumps({
            "version": 1,
            "run_id": "run_1",
            "runner_status": "failed",
            "runner_errors": 0,
            "planned": [{"test_id": "t1", "file": target, "line": line}],
            "manifests": {target: manifest},
            "source_closures": {target: closure},
            "tests": [{
                "test_id": "t1",
                "file": target,
                "line": line,
                "status": "failed",
                "expected_status": "passed",
                "retry": 0,
                "assertions": [],
                "unmatched_assertions": 0,
                "source_unchanged": True,
            }],
        }),
        encoding="utf-8",
    )
    pw_path = tmp_path / "playwright.json"
    pw_path.write_text(
        json.dumps({
            "suites": [{
                "specs": [{
                    "tests": [{
                        "results": [{
                            "status": "timedOut",
                            "error": {"message": "\x1b[31mTimeoutError: locator.click: Timeout 25000ms exceeded.\x1b[0m\nCall log:\n  - waiting for getByRole('button')"},
                        }]
                    }]
                }]
            }]
        }),
        encoding="utf-8",
    )
    res = read_execution_results(ev_path, spec_path, "run_1", 1)
    assert res.runner_error is not None
    assert "TimeoutError: locator.click: Timeout 25000ms exceeded" in res.runner_error
    assert "before behavioral assertion" in res.runner_error


def test_type_select_empty_delta_does_not_increment_n_stalls():
    import inspect
    import agents.flow_explorer as fe

    src = inspect.getsource(fe)
    assert 'last_executed_action not in ("type", "select")' in src
    assert 'last_executed_action in ("click", "navigate_back", "reload")' in src


def test_compact_workflow_trace_preserves_gap_status_and_surgeon_checks_both():
    import inspect
    from utils.trace_synthesis import compact_workflow_trace
    import agents.surgeon_unified as su

    compacted = compact_workflow_trace({
        "status": "gap",
        "gap": "Button click timed out",
        "actions": [],
    })
    assert compacted["status"] == "gap"
    assert compacted["gap"] == "Button click timed out"

    su_src = inspect.getsource(su)
    assert '"gap" in (obs_status.strip().lower(), comp_status.strip().lower())' in su_src


def test_bare_numeric_text_delta_never_emits_unscoped_get_by_text():
    from utils.ir_compiler import _extract_changed_text_deltas

    trace = {
        "actions": [
            {
                "action": {"action": "click", "target": {"role": "button", "name": "Filter"}},
                "before_snapshot": "- main:\n  - text: \"0\"",
                "after_snapshot": "- main:\n  - text: \"17\"",
            }
        ]
    }
    deltas = _extract_changed_text_deltas(trace, {"filter"})
    assert deltas == [], f"Bare numeric delta without named semantic ancestor must be skipped, got: {deltas}"
