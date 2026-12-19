import tempfile
import unittest
from pathlib import Path

from coding_agent.feedback.baseline import compare
from coding_agent.feedback.engine import FeedbackEngine
from coding_agent.feedback.state import Check, CheckResult, Finding


class BaselineTests(unittest.IsolatedAsyncioTestCase):
    def test_same_count_with_a_shifted_error_and_a_new_error(self):
        old = Finding("a", "error", "E1", 3, symbol="one")
        shifted = Finding("a", "error", "E1", 9, symbol="one")
        resolved = Finding("a", "error", "E1", 4, symbol="two")
        new = Finding("a", "error", "E2", 5, symbol="three")
        now = CheckResult("failed", (shifted, new))
        diff = compare(CheckResult("failed", (old, resolved)), now)
        self.assertEqual(diff.new, (new,))
        self.assertEqual(diff.existing, (shifted,))
        self.assertEqual(diff.resolved, (resolved,))
        self.assertEqual(compare(None, now).unknown, now.findings)

    async def test_capture_once_before_shell_and_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "app.py"
            path.write_text("old")
            reads = []
            check = Check("lint", "ruff", frozenset({"app.py"}))
            class Provider:
                def checks(self, event, files):
                    return [check]

                async def run(self, request):
                    reads.append(path.read_text())
                    return CheckResult("failed", (Finding("app.py", reads[-1]),))

            engine = FeedbackEngine(root, providers=[Provider()])
            before = await engine.before_tool("bash", {})
            path.write_text("new")
            await engine.after_tool("bash", {}, before, "Exit code 1")
            await engine.before_tool("edit", {"path": "app.py"})
            self.assertEqual(reads, ["old", "new"])
            self.assertEqual(engine.comparison(check).new[0].message, "new")
