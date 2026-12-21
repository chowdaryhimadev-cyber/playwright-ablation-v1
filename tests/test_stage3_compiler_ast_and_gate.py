"""Unit tests for Stage-3 assertion noise filter, AST Rules 8/13, sibling option anchoring, and fail-closed gate."""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from schemas.test_plan_ir import (
    AssertionCheckpoint,
    AssertionIR,
    AssertionKind,
    CheckpointCategory,
    LocatorChainIR,
    MatchMode,
    ProvenanceTag,
    SpecCallIR,
)
from utils.assertion_noise_filter import (
    deduplicate_intermediate_checkpoints,
    filter_noisy_other_region_assertions,
    is_noisy_counter_or_badge_token,
    merge_step_region_metadata,
    resolve_assertion_region,
)
from utils.locator_parser import parse_raw_locator_expr, serialize_parsed_locator
from utils.locator_resolver import (
    extract_unique_combobox_option_anchor,
    resolve_unnamed_control_locator,
)
from validators.action_ablation import run_action_ablation


def test_assertion_noise_filter_counters_dedup_and_region_merge():
    # 1. Noisy counter/badge tokens rejected; real words accepted
    for noisy in ("(6)", "(5)", "[12]", "3", "99+", "", "x", "\ue8f8"):
        assert is_noisy_counter_or_badge_token(noisy) is True
    for real in ("Widget Alpha", "In Stock", "Confirmed", "SKU-900"):
        assert is_noisy_counter_or_badge_token(real) is False

    # 2. Cross-step intermediate checkpoint deduplication
    def _mk_cp(step_num: int, anchor: str, val: str) -> AssertionIR:
        return AssertionIR(
            obligation_id="O1",
            provenance=ProvenanceTag.STATE_TRANSITION,
            description=f"Verify intermediate listitem '{anchor}' updated to '{val}'",
            kind=AssertionKind.TO_CONTAIN_TEXT,
            target_property="itemText",
            expected_value=val,
            checkpoint=AssertionCheckpoint(
                step_id=f"step_{step_num}",
                requirement_id="O1",
                expected_state=f"Row '{anchor}' shows '{val}' after step {step_num}",
                target_node_or_container="itemText",
                assertion_type=AssertionKind.TO_CONTAIN_TEXT,
                expected_value=val,
                category=CheckpointCategory.STATE_TRANSITION,
            ),
        )

    deduped = deduplicate_intermediate_checkpoints([
        (1, _mk_cp(1, "RowA", "Active")),
        (2, _mk_cp(2, "RowA", "Active")),
        (3, _mk_cp(3, "RowA", "Active")),
        (4, _mk_cp(4, "RowB", "Archived")),
    ])
    assert len(deduped) == 2
    assert deduped[0][0] == 1
    assert deduped[1][0] == 4

    # 3. Per-step region merge preserves earlier steps (never overwritten by empty last step)
    actions = [
        {
            "step_index": 0,
            "rendered_text_delta": {
                "target_region": "block_1",
                "same_region_added": ["Catalog Results"],
                "other_region_added": ["Sidebar BrandX"],
            },
        },
        {
            "step_index": 1,
            "rendered_text_delta": {
                "target_region": "block_2",
                "same_region_added": [],
                "other_region_added": [],
            },
        },
    ]
    by_step, unioned = merge_step_region_metadata(actions)
    assert "Catalog Results" in unioned["same_region_added"]
    assert "Sidebar BrandX" in unioned["other_region_added"]

    a_main = AssertionIR(
        obligation_id="O1",
        provenance=ProvenanceTag.STATE_TRANSITION,
        description="Catalog shown",
        kind=AssertionKind.TO_CONTAIN_TEXT,
        target_property="catLoc",
        expected_value="Catalog Results",
    )
    a_side = AssertionIR(
        obligation_id="O2",
        provenance=ProvenanceTag.STATE_TRANSITION,
        description="Sidebar shown",
        kind=AssertionKind.TO_CONTAIN_TEXT,
        target_property="sideLoc",
        expected_value="Sidebar BrandX",
    )
    a_outcome = AssertionIR(
        obligation_id="O3",
        provenance=ProvenanceTag.EXPLICIT_INTENT,
        description="Final cart outcome",
        kind=AssertionKind.TO_CONTAIN_TEXT,
        target_property="cartLoc",
        expected_value="Sidebar BrandX",
        checkpoint=AssertionCheckpoint(
            step_id="step_2",
            requirement_id="O3",
            expected_state="Final cart outcome",
            target_node_or_container="cartLoc",
            assertion_type=AssertionKind.TO_CONTAIN_TEXT,
            expected_value="Sidebar BrandX",
            category=CheckpointCategory.WORKFLOW_OUTCOME,
        ),
    )
    loc_map = {
        "catLoc": LocatorChainIR(property_name="catLoc", match_mode=MatchMode.TEXT_EXACT, value="Catalog Results"),
        "sideLoc": LocatorChainIR(property_name="sideLoc", match_mode=MatchMode.TEXT_EXACT, value="Sidebar BrandX"),
        "cartLoc": LocatorChainIR(property_name="cartLoc", match_mode=MatchMode.TEXT_EXACT, value="Sidebar BrandX"),
    }
    a_main.region_scope, a_main.source_region = resolve_assertion_region(a_main, loc_map, by_step, unioned)
    a_side.region_scope, a_side.source_region = resolve_assertion_region(a_side, loc_map, by_step, unioned)
    a_outcome.region_scope, a_outcome.source_region = resolve_assertion_region(a_outcome, loc_map, by_step, unioned)
    assert a_main.region_scope == "same_region"
    assert a_side.region_scope == "other_region"

    filtered = filter_noisy_other_region_assertions(
        [
            SpecCallIR(step_type="assertion", assertion=a_main),
            SpecCallIR(step_type="assertion", assertion=a_side),
            SpecCallIR(step_type="assertion", assertion=a_outcome),
        ],
        loc_map,
        workflow_goal="Verify Catalog Results in cart",
    )
    kept_ids = [sc.assertion.obligation_id for sc in filtered if sc.assertion]
    assert kept_ids == ["O1", "O3"]  # O2 dropped, O1 same_region & O3 WORKFLOW_OUTCOME preserved


def _run_ast_validator(ts_path: Path) -> subprocess.CompletedProcess:
    bp = ts_path.parent / "BasePage.ts"
    if not bp.exists():
        bp.write_text(
            "import { Locator, Page } from '@playwright/test';\n"
            "export class BasePage {\n"
            "  protected readonly page: Page;\n"
            "  protected readonly root: Locator;\n"
            "  constructor(page: Page) { this.page = page; this.root = page.locator(':root'); }\n"
            "}\n",
            encoding="utf-8",
        )
    return subprocess.run(
        ["node", "validators/ast_validator.js", str(ts_path)],
        capture_output=True,
        text=True,
    )


def test_ast_rule8_search_query_annotation_and_strict_auth_guard(tmp_path: Path):
    # 1. Annotated non-auth filter fill with context-sensitive literal PASSES
    ok_pom = tmp_path / "filterPage.ts"
    ok_pom.write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "import { BasePage } from './BasePage';\n"
        "export class FilterPage extends BasePage {\n"
        "  public readonly typeForHintsTextbox: Locator;\n"
        "  constructor(page: Page) {\n"
        "    super(page);\n"
        "    this.typeForHintsTextbox = this.root.getByRole('textbox', { name: 'Type for hints', exact: true });\n"
        "  }\n"
        "  public async applyFilter(): Promise<void> {\n"
        "    /* [VALUE_SOURCE: search_query] */ await this.typeForHintsTextbox.fill('Admin');\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    res_ok = _run_ast_validator(ok_pom)
    assert "[Rule 8:" not in (res_ok.stdout + res_ok.stderr)

    # 2. Same literal on auth-named locator FAILS even with annotation
    auth_pom = tmp_path / "loginPage.ts"
    auth_pom.write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "export class LoginPage {\n"
        "  public readonly usernameTextbox: Locator;\n"
        "  constructor(private readonly page: Page) {\n"
        "    this.usernameTextbox = this.page.getByRole('textbox', { name: 'Username', exact: true });\n"
        "  }\n"
        "  public async executeStep1(): Promise<void> {\n"
        "    /* [VALUE_SOURCE: search_query] */ await this.usernameTextbox.fill('Admin');\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    res_auth = _run_ast_validator(auth_pom)
    assert res_auth.returncode != 0
    assert "Rule 8" in (res_auth.stdout + res_auth.stderr)

    # 3. Same literal WITHOUT annotation FAILS
    untagged_pom = tmp_path / "untaggedPage.ts"
    untagged_pom.write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "export class UntaggedPage {\n"
        "  public readonly typeForHintsTextbox: Locator;\n"
        "  constructor(private readonly page: Page) {\n"
        "    this.typeForHintsTextbox = this.page.getByRole('textbox', { name: 'Type for hints', exact: true });\n"
        "  }\n"
        "  public async applyFilter(): Promise<void> {\n"
        "    await this.typeForHintsTextbox.fill('Admin');\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    res_untagged = _run_ast_validator(untagged_pom)
    assert res_untagged.returncode != 0
    assert "Rule 8" in (res_untagged.stdout + res_untagged.stderr)

    # 4. Hardcoded password ALWAYS fails even with search_query annotation
    pwd_pom = tmp_path / "pwdPage.ts"
    pwd_pom.write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "export class PwdPage {\n"
        "  public readonly filterTextbox: Locator;\n"
        "  constructor(private readonly page: Page) {\n"
        "    this.filterTextbox = this.page.getByRole('textbox', { name: 'Filter', exact: true });\n"
        "  }\n"
        "  public async applyFilter(): Promise<void> {\n"
        "    /* [VALUE_SOURCE: search_query] */ await this.filterTextbox.fill('password123');\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    res_pwd = _run_ast_validator(pwd_pom)
    assert res_pwd.returncode != 0
    assert "Rule 8" in (res_pwd.stdout + res_pwd.stderr)


def test_ast_rule13_sibling_option_has_text_and_parser(tmp_path: Path):
    snap_distinct = (
        "- generic:\n"
        "  - combobox [ref=c1]:\n"
        '    - option "Low" [selected]\n'
        '    - option "100"\n'
        '    - option "200"\n'
        "  - combobox [ref=c2]:\n"
        '    - option "High" [selected]\n'
        '    - option "100"\n'
        '    - option "200"\n'
    )
    assert extract_unique_combobox_option_anchor(snap_distinct, target_ref="c1") == "Low"
    assert extract_unique_combobox_option_anchor(snap_distinct, target_ref="c2") == "High"

    loc_c1 = resolve_unnamed_control_locator(
        {"role": "combobox", "ref": "c1", "observed_index": 0},
        "lowBoundCombo",
        [],
        before_snapshot=snap_distinct,
    )
    assert loc_c1 is not None
    assert loc_c1.has_text == "Low"
    assert loc_c1.match_mode == MatchMode.NONE

    # Shared options across both sibling comboboxes -> fails closed (returns None)
    snap_shared = (
        "- generic:\n"
        "  - combobox [ref=c1]:\n"
        '    - option "100"\n'
        '    - option "200"\n'
        "  - combobox [ref=c2]:\n"
        '    - option "100"\n'
        '    - option "200"\n'
    )
    assert extract_unique_combobox_option_anchor(snap_shared, target_ref="c1") is None
    assert resolve_unnamed_control_locator(
        {"role": "combobox", "ref": "c1", "observed_index": 0},
        "sharedCombo",
        [],
        before_snapshot=snap_shared,
    ) is None

    # Bare naked combobox with no container and no has_text still fails Pydantic Rule 13
    with pytest.raises(ValidationError):
        LocatorChainIR(property_name="bareCombo", role="combobox", match_mode=MatchMode.NONE)

    # locator_parser round-trips .filter({ hasText: "Low" })
    parsed = parse_raw_locator_expr('getByRole("combobox").filter({ hasText: "Low" })')
    assert parsed is not None
    assert parsed.has_text == "Low"
    assert parsed.is_naked_interactive_role is False
    assert serialize_parsed_locator(parsed) == 'getByRole("combobox").filter({ hasText: "Low" })'

    # AST Rule 13 accepts .filter({ hasText: "Low" }) and rejects bare getByRole("combobox")
    good_combo = tmp_path / "goodComboPage.ts"
    good_combo.write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "import { BasePage } from './BasePage';\n"
        "export class GoodComboPage extends BasePage {\n"
        "  public readonly lowCombo: Locator;\n"
        "  constructor(page: Page) {\n"
        "    super(page);\n"
        "    this.lowCombo = this.root.getByRole('combobox').filter({ hasText: 'Low' });\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    res_good = _run_ast_validator(good_combo)
    assert "[Rule 13:" not in (res_good.stdout + res_good.stderr)

    bad_combo = tmp_path / "badComboPage.ts"
    bad_combo.write_text(
        "import { Locator, Page } from '@playwright/test';\n"
        "export class BadComboPage {\n"
        "  public readonly bareCombo: Locator;\n"
        "  constructor(private readonly page: Page) {\n"
        "    this.bareCombo = this.page.getByRole('combobox');\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    res_bad = _run_ast_validator(bad_combo)
    assert res_bad.returncode != 0
    assert "Rule 13" in (res_bad.stdout + res_bad.stderr)


def test_bucket5_fail_closed_verdict_precedence(tmp_path: Path):
    spec = tmp_path / "sample.spec.ts"
    pom = tmp_path / "samplePage.ts"
    pom.write_text(
        "export class SamplePage {\n"
        "  public async executeStep1(): Promise<void> {\n"
        "    await this.btnA.click();\n"
        "    await this.btnB.click();\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    spec.write_text(
        "import { test, expect } from '@playwright/test';\n"
        "test('sample', async ({ page }) => {\n"
        "  await samplePage.executeStep1();\n"
        "  await expect(page.getByText('Done')).toBeVisible();\n"
        "});\n",
        encoding="utf-8",
    )

    # Case 1: 1 KILLED + 1 INFRA_ERROR, 0 SURVIVED -> MUST return INFRA_ERROR and returncode=1
    fake_outcomes_infra = [
        {"verdict": "KILLED", "classification": "killed", "detailed_verdict": "KILLED_DIRECT", "setup_ran": False, "teardown_ran": False, "teardown_exit_code": None},
        {"verdict": "ERROR", "classification": "errored", "detailed_verdict": "INFRA_ERROR", "setup_ran": False, "teardown_ran": False, "teardown_exit_code": None},
    ]
    with patch("validators.action_ablation._execute_single_ablation", side_effect=fake_outcomes_infra):
        res_infra = run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
            ablation_workers=1,
        )
    assert res_infra["verdict"] == "INFRA_ERROR"
    assert res_infra["returncode"] == 1
    assert res_infra["infra_error_count"] == 1
    assert res_infra["killed_direct_count"] == 1

    # Case 2: 1 SURVIVED + 1 INFRA_ERROR -> SURVIVED takes precedence over INFRA_ERROR
    fake_outcomes_surv = [
        {"verdict": "SURVIVED", "classification": "survived", "detailed_verdict": "SURVIVED", "setup_ran": False, "teardown_ran": False, "teardown_exit_code": None},
        {"verdict": "ERROR", "classification": "errored", "detailed_verdict": "INFRA_ERROR", "setup_ran": False, "teardown_ran": False, "teardown_exit_code": None},
    ]
    with patch("validators.action_ablation._execute_single_ablation", side_effect=fake_outcomes_surv):
        res_surv = run_action_ablation(
            spec,
            pom,
            normal_passed=True,
            ablation_mode="single_action",
            ablation_workers=1,
        )
    assert res_surv["verdict"] == "SURVIVED"
    assert res_surv["returncode"] == 1
