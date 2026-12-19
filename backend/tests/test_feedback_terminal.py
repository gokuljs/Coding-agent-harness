import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from coding_agent.tools import WorkspaceTools

APP = r"""
import os, sys, tty
tty.setraw(0)
print("\x1b[2J\x1b[Hfocus: first", end="", flush=True)
while True:
    key = os.read(0, 1)
    focus = 'second' if key == b'\t' and sys.argv[1] == 'fixed' else 'first'
    print(f"\x1b[2J\x1b[Hfocus: {focus}\x1b[2;1Hwidth={os.get_terminal_size(0).columns}", end="", flush=True)
"""


class TerminalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        arena = tempfile.TemporaryDirectory()
        self.addCleanup(arena.cleanup)
        self.tools = WorkspaceTools(Path(arena.name))
        self.addAsyncCleanup(self.tools.runtime.close)

    async def terminal(self, action, **args):
        item = await self.tools.prepare("terminal", dict(name="fixture", action=action, **args))
        if args.get("argv") or args.get("keys"):
            self.assertIsNotNone(item.approval)
        return json.loads(await item.execute())

    async def test_rendered_frames_show_the_focus_bug_and_repair(self):
        for version in ("broken", "fixed"):
            first = await self.terminal("start", argv=[sys.executable, "-c", APP, version],
                                        expected_text="focus: first")
            self.assertEqual(first["status"], "passed", first)
            frame = await self.terminal("interact", keys="\t", columns=60, rows=12,
                                        expected_text="focus: second", timeout_seconds=.4)
            self.assertEqual(frame["status"], "passed" if version == "fixed" else "failed")
            self.assertIn("width=60", frame["screen"])
            self.assertNotIn("\x1b", frame["screen"])
            self.assertEqual(frame["cursor"]["row"], 2)
            self.assertEqual((await self.terminal("stop"))["status"], "stopped")
            with self.assertRaises(ProcessLookupError):
                os.kill(first["pid"], 0)

    async def test_terminal_close_stops_an_interactive_child(self):
        frame = await self.terminal("start", argv=[sys.executable, "-c", APP, "fixed"],
                                    expected_text="focus: first")
        await self.tools.runtime.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(frame["pid"], 0)
