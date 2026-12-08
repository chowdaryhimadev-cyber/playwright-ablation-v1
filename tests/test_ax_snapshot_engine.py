"""Production regression tests for utils/ax_snapshot_engine.py and observed_target_codegen.py."""
import unittest

from utils.ax_snapshot_engine import (
    CURSOR_DETECTION_JS,
    IFRAME_CONTROLS_JS,
    LABEL_OBSTRUCTION_CHECK_JS,
    SHADOW_DOM_CONTROLS_JS,
    RefMap,
    RoleNameTracker,
    compact_tree,
    diff_snapshots,
    drop_natively_interactive,
    hint_targets,
    normalize_ax_role,
    promote_hidden_inputs,
)
from utils.observed_target_codegen import disambiguate_observed_targets


class TestAXSnapshotEngine(unittest.TestCase):
    def test_compact_tree_prunes_empty_wrappers(self):
        raw = '- generic\n  - generic\n    - button "Buy" [ref=e1]\n  - generic'
        self.assertEqual(compact_tree(raw, True), '- generic\n  - generic\n    - button "Buy" [ref=e1]')

    def test_role_name_tracker_counts_per_context(self):
        tracker = RoleNameTracker()
        self.assertEqual(tracker.track("button", "Add", 0), 0)
        self.assertEqual(tracker.track("button", "Add", 1), 1)
        self.assertEqual(tracker.get_duplicates(), {"button:Add": 2})

    def test_hint_targets_flags_empty_and_shared_only(self):
        nodes = [
            {"ref": "e1", "role": "button", "name": "Add"},
            {"ref": "e2", "role": "button", "name": "Add"},
            {"ref": "e3", "role": "button", "name": "Save"},
            {"ref": "e4", "role": "button", "name": ""},
        ]
        self.assertEqual(hint_targets(nodes), [0, 1, 3])

    def test_diff_snapshots_fast_path_and_changes(self):
        same = diff_snapshots("a\nb", "a\nb")
        self.assertFalse(same.changed)
        self.assertEqual(same.diff, "")
        changed = diff_snapshots("a\nb", "a\nc")
        self.assertTrue(changed.changed)
        self.assertEqual((changed.additions, changed.removals, changed.unchanged), (1, 1, 1))

    def test_ref_map_document_invalidation(self):
        rm = RefMap()
        self.assertFalse(rm.begin_document("s1", "f1", "l1"))
        rm.add_with_frame("e1", 42, "button", "Buy", 0, "f1", ("s1", "l1"))
        self.assertTrue(rm.begin_document("s1", "f1", "l1"))
        self.assertIsNotNone(rm.get("e1"))
        self.assertFalse(rm.begin_document("s1", "f1", "l2"))
        self.assertIsNone(rm.get("e1"))

    def test_normalize_ax_role(self):
        self.assertEqual(normalize_ax_role("RootWebArea"), "document")
        self.assertEqual(normalize_ax_role("DisclosureTriangle"), "button")

    def test_promote_hidden_inputs_and_drop_native(self):
        nodes = [{"role": "generic", "name": "", "backend_node_id": 99}]
        cursor_map = {99: {"hiddenInputType": "checkbox", "hiddenInputChecked": "false", "text": "XL"}}
        promoted = promote_hidden_inputs(nodes, cursor_map)
        self.assertEqual(promoted[0]["role"], "checkbox")
        self.assertEqual(promoted[0]["name"], "XL")

        filtered = drop_natively_interactive(
            {10: {"native": True, "text": "Submit"}, 11: {"native": False, "text": "Card"}},
            [{"backend_node_id": 10, "role": "button"}],
        )
        self.assertNotIn(10, filtered)
        self.assertIn(11, filtered)

    def test_cursor_and_label_js_present(self):
        self.assertIn("data-qa-cursor-id", CURSOR_DETECTION_JS)
        self.assertIn("data-qa-iframe-id", IFRAME_CONTROLS_JS)
        self.assertIn("openOrClosedShadowRoot", SHADOW_DOM_CONTROLS_JS)
        self.assertIn("hitLabel.control", LABEL_OBSTRUCTION_CHECK_JS)

    def test_disambiguate_no_double_nth_and_respects_verified_locator(self):
        pom = (
            "export class HomePage {\n"
            "  constructor(page: Page) {\n"
            "    this.addToCartButtons = page.getByRole('button', { name: 'Add to cart' });\n"
            "  }\n"
            "  async add() { await this.addToCartButtons.nth(2).click(); }\n"
            "}\n"
        )
        trace = {"actions": [{"action": "click", "target": {"role": "button", "name": "Add to cart", "observed_count": 16, "observed_index": 2}}]}
        self.assertEqual(disambiguate_observed_targets(pom, trace).count(".nth(2)"), 1)

        pom2 = "this.btn = page.getByRole('button', { name: 'Add to cart' }).nth(2);"
        trace2 = {"actions": [{"action": "click", "target": {"role": "button", "name": "Add to cart", "observed_count": 16, "observed_index": 2, "playwright_locator": "getByRole('button', { name: 'Add to cart' }).nth(2)"}}]}
        self.assertEqual(disambiguate_observed_targets(pom2, trace2), pom2)

        pom3 = "this.freeHeading = page.getByRole('heading', { name: 'Free', exact: true });"
        trace3 = {"actions": [], "duplicate_roles": {"heading:Free": 2}}
        self.assertEqual(
            disambiguate_observed_targets(pom3, trace3),
            "this.freeHeading = page.getByRole('heading', { name: 'Free', exact: true }).first();",
        )

        pom4 = "this.card = page.getByRole('link', { name: /^Issues(?:\\s*\\(\\d[\\d,.kKmM]*\\))?$/i });"
        trace4 = {
            "actions": [{
                "action": "click",
                "target": {
                    "role": "link",
                    "name": "Issues (29)",
                    "landmark": {"role": "navigation", "name": "Repository"},
                    "observed_index": 0,
                    "snapshot_role_records": [
                        ["link", "Issues (29)", "navigation", "Repository"],
                        ["link", "Issues", "navigation", "Issue filters"],
                    ],
                },
            }],
            "final_role_names": [["link", "Issues (29)"], ["link", "Issues"]],
        }
        out4 = disambiguate_observed_targets(pom4, trace4)
        self.assertEqual(
            out4,
            "this.card = page.getByRole('navigation', { name: 'Repository', exact: true }).getByRole('link', { name: /^Issues(?:\\s*\\(\\d[\\d,.kKmM]*\\))?$/i });",
        )
        self.assertNotIn(".first()", out4)

    def test_string_collision_exact_landmark_nth_without_first(self):
        # Step 1: exact: true count === 1 -> emit exact: true without .first()
        pom1 = "this.writingTestsLink = this.page.getByRole('link', { name: 'Writing tests' });"
        trace1 = {
            "actions": [{
                "action": "click",
                "target": {
                    "role": "link",
                    "name": "Writing tests",
                    "snapshot_role_records": [
                        ["link", "Writing tests", "navigation", "Docs sidebar"],
                        ["link", "Next Writing tests »", "navigation", "Docs pages"],
                    ],
                },
            }]
        }
        out1 = disambiguate_observed_targets(pom1, trace1)
        self.assertEqual(out1, "this.writingTestsLink = this.page.getByRole('link', { name: 'Writing tests', exact: true });")
        self.assertNotIn(".first()", out1)

        # Step 2: exact: true count > 1 -> scope inside nearest named landmark/container with exact: true
        pom2 = "this.docsLink = this.page.getByRole('link', { name: 'Docs' });"
        trace2 = {
            "actions": [{
                "action": "click",
                "target": {
                    "role": "link",
                    "name": "Docs",
                    "landmark": {"role": "navigation", "name": "Main"},
                    "observed_index": 0,
                    "snapshot_role_records": [
                        ["link", "Docs", "navigation", "Main"],
                        ["link", "Docs", "contentinfo", "Footer"],
                    ],
                },
            }]
        }
        out2 = disambiguate_observed_targets(pom2, trace2)
        self.assertEqual(
            out2,
            "this.docsLink = this.page.getByRole('navigation', { name: 'Main', exact: true }).getByRole('link', { name: 'Docs', exact: true });",
        )
        self.assertNotIn(".first()", out2)

        # Step 3: still ambiguous inside same container -> trace-recorded .nth(observed_index)
        pom3 = "this.dupLink = this.page.getByRole('link', { name: 'Docs' });"
        trace3 = {
            "actions": [{
                "action": "click",
                "target": {
                    "role": "link",
                    "name": "Docs",
                    "landmark": {"role": "main", "name": ""},
                    "observed_index": 1,
                    "snapshot_role_records": [
                        ["link", "Docs", "main", ""],
                        ["link", "Docs", "main", ""],
                    ],
                },
            }]
        }
        out3 = disambiguate_observed_targets(pom3, trace3)
        self.assertEqual(
            out3,
            "this.dupLink = this.page.getByRole('main').getByRole('link', { name: 'Docs', exact: true }).nth(1);",
        )
        self.assertNotIn(".first()", out3)


if __name__ == "__main__":
    unittest.main()
