"""Run with .venv/bin/python benchmarks/startup.py on a configured checkout."""

import argparse
import fcntl
import json
import math
import os
import pty
import select
import signal
import statistics
import struct
import subprocess
import tempfile
import termios
from pathlib import Path
from time import monotonic

import pyte

ROOT = Path(__file__).resolve().parents[1]
TITLE = "Bench chat"
REPLY = "Latest saved reply"


def seed(home, project, count):
    profile = home / ".config/cipher/settings.json"
    profile.parent.mkdir(mode=0o700, parents=True)
    profile.write_text(json.dumps(dict(version=1, complete=True, provider="self-hosted", model="test",
                                       endpoint="http://127.0.0.1:1/v1", execution="local", tracing=False)))
    profile.chmod(0o600)
    folder = home / ".local/state/cipher/sessions"
    folder.mkdir(mode=0o700, parents=True)
    other = home / "unrelated"
    other.mkdir()
    for i in range(count):
        root = project if i % 10 == 0 or i == count - 1 else other
        info = root.stat()
        title = f"{TITLE} {i}"
        messages = [{"kind": "request", "parts": [{"part_kind": "user-prompt", "content": title}]},
                    {"kind": "response", "parts": [{"part_kind": "text", "content": "Synthetic reply " * 30}]}]
        if i == count - 1:
            messages = messages * 100 + [messages[0], {"kind": "response", "parts": [
                {"part_kind": "text", "content": REPLY}]}]
        data = dict(workspace=str(root), identity=[info.st_dev, info.st_ino], provider="self-hosted",
                    model="test", execution="local", title=title, messages=messages)
        path = folder / f"{i:032x}.json"
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        os.utime(path, (1_700_000_000 + i,) * 2)


def trial(home, project, count, submit=False):
    env = dict(PATH=os.environ["PATH"], HOME=str(home), TERM="xterm-256color", LANG="en_US.UTF-8",
               XDG_STATE_HOME=str(home / ".local/state"), XDG_CONFIG_HOME=str(home / ".config"),
               UV_OFFLINE="1", UV_NO_SYNC="1", UV_CACHE_DIR=os.environ.get("UV_CACHE_DIR", str(home / ".cache/uv")),
               CIPHER_EXECUTION="local", LOGFIRE_SEND_TO_LOGFIRE="false", CIPHER_SOCRATICODE_ROOT="",
               CODING_AGENT_PROVIDER="self-hosted", CODING_AGENT_MODEL="test", CODING_AGENT_API_KEY="fixture-only",
               CODING_AGENT_BASE_URL="http://127.0.0.1:1/v1", AWS_EC2_METADATA_DISABLED="true")
    master, slave = pty.openpty()
    attr = termios.tcgetattr(slave)
    attr[3] &= ~(termios.ECHO | termios.ECHONL)
    termios.tcsetattr(slave, termios.TCSANOW, attr)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 120, 0, 0))
    screen = pyte.Screen(120, 36)
    stream = pyte.ByteStream(screen)
    started = monotonic()
    process = subprocess.Popen([ROOT / ".venv/bin/cipher"], cwd=project, env=env, start_new_session=True,
                               stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)

    def wait_for(marker, start, retry=False):
        deadline = start + 8
        typed = 0
        while monotonic() < deadline and process.poll() is None:
            if retry and monotonic() - typed >= .02:
                os.write(master, b"q")
                typed = monotonic()
            if select.select([master], [], [], .01)[0]:
                data = os.read(master, 65536)
                if not data:
                    break
                stream.feed(data)
                lines = screen.display
                if marker in "\n".join(lines[-6:] if retry else lines):
                    return round((monotonic() - start) * 1000, 1)
        raise RuntimeError(f"Timed out waiting for {marker!r} (exit {process.poll()})")

    try:
        times = {"typing": wait_for("q", started, retry=True)}
        if submit:
            start = monotonic()
            os.write(master, b"\r")
            times["submit_to_user_turn"] = wait_for("You", start)
            return times
        start = monotonic()
        os.write(master, b"\x02")
        times["list"] = wait_for(TITLE if count else "conversations", start)
        if count:
            for _ in range(2):
                os.write(master, b"\x1b[B")
                until = monotonic() + .15
                while monotonic() < until and select.select([master], [], [], .04)[0]:
                    stream.feed(os.read(master, 65536))
                if any("▸" in line and TITLE in line for line in screen.display):
                    break
            start = monotonic()
            os.write(master, b"\r")
            times["latest"] = wait_for(REPLY, start)
        return times
    finally:
        if process.poll() is None:
            os.write(master, b"\x03")
            deadline = monotonic() + .6
            while process.poll() is None and monotonic() < deadline:
                if select.select([master], [], [], .02)[0]:
                    try:
                        if not os.read(master, 65536):
                            break
                    except OSError:
                        break
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)
        os.close(master)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=100)
    parser.add_argument("--chats", type=int, nargs="+", default=[0, 10000])
    args = parser.parse_args()
    if args.runs < 1 or min(args.chats) < 0:
        parser.error("Use a positive run count and nonnegative history sizes.")
    for count in args.chats:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project = home / "project"
            project.mkdir()
            seed(home, project, count)
            print(count, "chats, first launch (ms)", trial(home, project, count), flush=True)
            if not count:
                print("Local worker sample (ms)", trial(home, project, count, submit=True), flush=True)
            runs = [trial(home, project, count) for _ in range(args.runs)]
            for name in runs[0]:
                values = sorted(row[name] for row in runs)
                print(count, name, len(runs), "runs (ms), median", statistics.median(values),
                      "p95", values[math.ceil(len(values) * .95) - 1], flush=True)


if __name__ == "__main__":
    main()
