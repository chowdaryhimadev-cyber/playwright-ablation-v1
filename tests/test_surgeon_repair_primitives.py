from utils.repair_integrity import locator_only_repair, monotonic_spec_repair
from utils.surgical_patcher import (
    PatchIndex,
    PatchRecord,
    apply_search_replace_blocks,
    parse_search_replace_blocks,
    replace_most_similar_chunk,
)

WHOLE = (
    "test('flow', async ({ page }) => {\n"
    "    await pageObj.open();\n"
    "    await pageObj.submitButton.click();\n"
    "    await expect(pageObj.banner).toBeVisible();\n"
    "});\n"
)


def test_search_replace_4tier_deterministic_and_no_fuzzy_corruption():
    # Tier 1: exact
    out = replace_most_similar_chunk(WHOLE, "    await pageObj.open();\n", "    await pageObj.open();\n    await pageObj.fill();\n")
    assert out is not None and "pageObj.fill()" in out

    # Tier 2: uniform indent offset (search has no indent, file has 4 spaces)
    out = replace_most_similar_chunk(WHOLE, "await pageObj.open();\n", "await pageObj.reopen();\n")
    assert out is not None and "    await pageObj.reopen();\n" in out

    # Tier 3: spurious leading blank line
    part = "\n    await pageObj.open();\n    await pageObj.submitButton.click();\n"
    out = replace_most_similar_chunk(WHOLE, part, "    await pageObj.open();\n")
    assert out is not None and "submitButton" not in out

    # Tier 4: paired ... elision
    part = "test('flow', async ({ page }) => {\n...\n});\n"
    rep = "test('flow2', async ({ page }) => {\n...\n});\n"
    out = replace_most_similar_chunk(WHOLE, part, rep)
    assert out is not None and "test('flow2'" in out

    # Mismatch: no fuzzy overwrite
    assert replace_most_similar_chunk(WHOLE, "    await pageObj.opne();\n", "x\n") is None

    # Reflection feedback: Did you mean + idempotency warning
    blocks = parse_search_replace_blocks(
        "```\n<<<<<<< SEARCH\n    await pageObj.opne();\n=======\n    await pageObj.open();\n>>>>>>> REPLACE\n```"
    )
    assert blocks == [("    await pageObj.opne();\n", "    await pageObj.open();\n")]
    res = apply_search_replace_blocks(WHOLE, blocks)
    assert not res.ok and res.content == WHOLE
    assert "SearchReplaceNoExactMatch" in res.feedback
    assert "Did you mean to match some of these actual lines" in res.feedback
    assert "already in" in res.feedback


def test_patch_index_accumulates_stage_feedback():
    idx = PatchIndex()
    idx.register(PatchRecord(handle="m", attempt=0, stage="search_replace", passed=False, failure_reason="no match"))
    idx.add_feedback("m", "fix the search block")
    idx.register(PatchRecord(handle="m", attempt=1, stage="ast_validator", passed=False, failure_reason="rule 9"))
    text = idx.format_feedback_history()
    assert "attempt 0 stage=search_replace" in text
    assert "fix the search block" in text
    assert "attempt 1 stage=ast_validator" in text
    assert len(idx.records) == 2


SPEC_BEFORE = """import { test, expect } from '@playwright/test';
test('flow', async ({ page }) => {
  await pageObj.open();
  await expect(pageObj.banner).toBeVisible();
});
"""


def test_monotonic_spec_repair_allows_strengthening_and_blocks_weakening():
    added = SPEC_BEFORE.replace(
        "});\n",
        "  await expect(pageObj.total).toHaveText('3');\n});\n",
    )
    assert monotonic_spec_repair(SPEC_BEFORE, added) is True

    upgraded = SPEC_BEFORE.replace("toBeVisible()", "toHaveText('Welcome')")
    assert monotonic_spec_repair(SPEC_BEFORE, upgraded) is True

    deleted = SPEC_BEFORE.replace("  await expect(pageObj.banner).toBeVisible();\n", "  await pageObj.open();\n")
    assert monotonic_spec_repair(SPEC_BEFORE, deleted) is False

    fixme = SPEC_BEFORE.replace("test('flow',", "test.fixme('flow',")
    assert monotonic_spec_repair(SPEC_BEFORE, fixme) is False


def test_locator_only_repair_remains_strict():
    before = (
        "import { expect } from '@playwright/test';\n"
        "class P { a() { return this.page.getByRole('button', { name: 'Old' }); } }\n"
        "async function f(p: any) { await expect(p.x).toBeVisible(); }\n"
    )
    assertion_edit = before.replace("toBeVisible()", "toHaveText('x')")
    assert locator_only_repair(before, assertion_edit) is False
    locator_edit = before.replace("'Old'", "'New'")
    assert locator_only_repair(before, locator_edit) is True
