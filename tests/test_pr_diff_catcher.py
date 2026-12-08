"""Unit tests for utils/pr_diff_catcher.py."""
import tempfile
import unittest
from pathlib import Path

from utils.pr_diff_catcher import extract_git_diff, infer_catching_workflow


class TestPRDiffCatcher(unittest.TestCase):
    def test_extract_git_diff_from_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".diff", delete=False, encoding="utf-8") as tmp:
            tmp.write("diff --git a/app.py b/app.py\n+++ b/app.py\n+print('hi')\n")
            path = tmp.name
        try:
            diff = extract_git_diff(".", diff_file=path)
            self.assertIn("+++ b/app.py", diff)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_infer_catching_workflow_non_empty(self):
        wf = infer_catching_workflow("+++ b/checkout.tsx\n+  return <button>Pay</button>;\n")
        self.assertIsInstance(wf, str)
        self.assertGreater(len(wf.strip()), 10)


if __name__ == "__main__":
    unittest.main()
