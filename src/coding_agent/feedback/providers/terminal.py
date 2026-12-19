"""Drive a PTY as the application user and return its rendered character grid."""

import asyncio
import errno
import os
import pty
import sys
import termios
from contextlib import suppress
from typing import Literal

from pydantic import Field

from ...tools import _Arguments


class TerminalRequest(_Arguments):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    action: Literal["start", "interact", "stop"]
    argv: list[str] = Field(default_factory=list, max_length=128)
    cwd: str = "."
    keys: str = Field(default="", max_length=1024)
    columns: int | None = Field(default=None, ge=10, le=240)
    rows: int | None = Field(default=None, ge=2, le=80)
    expected_text: str = Field(default="", max_length=1024)
    timeout_seconds: float = Field(default=3, ge=.1, le=15)


# A child in its own session must acquire the terminal before opening /dev/tty.
# Run this after privilege drop, without a preexec_fn in the threaded runner.
_ATTACH = """
import fcntl, os, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
os.execvp(sys.argv[1], sys.argv[1:])
"""


class Terminal:
    def __init__(self, args, manager):
        import pyte

        self.manager = manager
        self.key = "terminal:" + args.name
        self.screen = pyte.Screen(args.columns or 80, args.rows or 24)
        self.stream = pyte.ByteStream(self.screen)
        self.loop = asyncio.get_running_loop()
        self.master = None

    async def start(self, args):
        self.master, slave = pty.openpty()
        try:
            os.set_blocking(self.master, False)
            termios.tcsetwinsize(slave, (self.screen.lines, self.screen.columns))
            self.process = await self.manager.start(
                self.key, [sys.executable, "-I", "-c", _ATTACH, *args.argv],
                self.manager.root / args.cwd, terminal_fd=slave,
            )
            self.loop.add_reader(self.master, self._read)
        finally:
            os.close(slave)

    def _read(self):
        try:
            data = os.read(self.master, 8192)
        except BlockingIOError:
            return
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            data = b""
        if data:
            self.stream.feed(data)
        else:
            self.loop.remove_reader(self.master)

    async def frame(self, args):
        if args.columns or args.rows:
            self.screen.resize(lines=args.rows, columns=args.columns)
            termios.tcsetwinsize(self.master, (self.screen.lines, self.screen.columns))
        keys = args.keys.encode()
        async with asyncio.timeout(args.timeout_seconds):
            while keys:
                try:
                    keys = keys[os.write(self.master, keys):]
                except BlockingIOError:
                    await asyncio.sleep(.01)
        deadline = self.loop.time() + (args.timeout_seconds if args.expected_text else .15)
        while True:
            await asyncio.sleep(.02)
            text = "\n".join(row.rstrip() for row in self.screen.display).rstrip()
            if args.expected_text and args.expected_text in text:
                break
            if self.loop.time() >= deadline or self.process.returncode is not None:
                break
        status = "observed"
        if args.expected_text:
            status = "passed" if args.expected_text in text else "failed"
        return dict(status=status, screen=text, pid=self.process.pid, exit_code=self.process.returncode,
                    cursor=dict(row=self.screen.cursor.y + 1, column=self.screen.cursor.x + 1))

    async def close(self):
        try:
            # Close the process group before hanging up its controlling terminal.
            await self.manager.stop(self.key)
        finally:
            if self.master is not None:
                self.loop.remove_reader(self.master)
                with suppress(OSError):
                    os.close(self.master)
                self.master = None
