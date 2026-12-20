import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from coding_agent.agent_workspace import LocalBranch
from coding_agent.microvm_patch import PatchConflict


class BranchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = self.root / "example"
        self.source.write_text("first\nsecond\nlast\n")

    def branch(self, *inputs):
        branch = LocalBranch(self.root)
        self.addCleanup(branch.close)
        branch.prepare(inputs)
        return branch

    def test_dependents_see_prerequisites_without_publishing_their_changes(self):
        a = self.branch()
        (a.path / "one").write_text("one")
        first = a.finish()
        b = self.branch(first)
        self.assertEqual((b.path / "one").read_text(), "one")
        (b.path / "two").write_text("two")
        second = b.finish()
        c = self.branch(second)
        self.assertEqual((c.path / "one").read_text(), "one")
        self.assertEqual((c.path / "two").read_text(), "two")
        self.assertFalse((self.root / "one").exists())
        self.assertEqual(first.merge(self.root), ["one"])
        self.assertEqual(second.merge(self.root), ["two"])

    def test_merge_disjoint_text_and_reject_conflicting_batch_without_partial_changes(self):
        one, two, three = self.branch(), self.branch(), self.branch()
        (one.path / "example").write_text("left\nsecond\nlast\n")
        (two.path / "example").write_text("first\nsecond\nright\n")
        (three.path / "example").write_text("conflict\nsecond\nlast\n")
        (three.path / "other").write_text("unchanged")
        one.finish().merge(self.root)
        two.finish().merge(self.root)
        with self.assertRaises(PatchConflict):
            three.finish().merge(self.root)
        self.assertEqual(self.source.read_text(), "left\nsecond\nright\n")
        self.assertFalse((self.root / "other").exists())
