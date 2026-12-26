"""Run with .venv/bin/python benchmarks/startup.py on a configured checkout."""

import argparse
import fcntl
import json
import math
import os
import pty
import select
import statistics
import struct
import subprocess
import tempfile
import termios
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic

import pyte

ROOT = Path(__file__).resolve().parents[1]
TITLE = "Bench chat"
REPLY = "Latest saved reply"
TEST_REPLY = "Fixture response"
OFFLINE = "http://127.0.0.1:1/v1"


def seed(home, project, count, endpoint=OFFLINE):
    profile = home / ".config/cipher/settings.json"
    profile.parent.mkdir(mode=0o700, parents=True)
    profile.write_text(json.dumps(dict(version=1, complete=True, provider="self-hosted", model="test",
                                       endpoint=endpoint, execution="local", tracing=False)))
    profile.chmod(0o600)
    from coding_agent import session_store

    os.environ["XDG_STATE_HOME"] = str(home / ".local/state")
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
        session_store.save(f"{i:032x}", data)


def environment(home, endpoint):
    return dict(PATH=os.environ["PATH"], HOME=str(home), TERM="xterm-256color", LANG="en_US.UTF-8",
               XDG_STATE_HOME=str(home / ".local/state"), XDG_CONFIG_HOME=str(home / ".config"),
               UV_OFFLINE="1", UV_NO_SYNC="1", UV_CACHE_DIR=os.environ.get("UV_CACHE_DIR", str(home / ".cache/uv")),
               CIPHER_EXECUTION="local", LOGFIRE_SEND_TO_LOGFIRE="false", CIPHER_SOCRATICODE_ROOT="",
               CODING_AGENT_PROVIDER="self-hosted", CODING_AGENT_MODEL="test", CODING_AGENT_API_KEY="fixture-only",
               CODING_AGENT_BASE_URL=endpoint, AWS_EC2_METADATA_DISABLED="true")


def trial(home, project, count, submit=False, *, endpoint=OFFLINE, wait_for_welcome=False):
    env = environment(home, endpoint)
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

    typed_count = 0

    def wait_for(marker, start, retry=False):
        nonlocal typed_count
        deadline = start + 8
        typed = 0
        while monotonic() < deadline and process.poll() is None:
            if retry and monotonic() - typed >= .02:
                typed_count += os.write(master, b"q")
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
            if endpoint != OFFLINE:
                times["submit_to_reply"] = wait_for(TEST_REPLY, start)
                times["keystrokes"] = typed_count
            return times
        if wait_for_welcome:
            times["welcome"] = wait_for("Ctrl+B", started)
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
            os.write(master, b"\x1b\x03")
            deadline = monotonic() + 2
            while process.poll() is None and monotonic() < deadline:
                if select.select([master], [], [], .02)[0]:
                    try:
                        if not os.read(master, 65536):
                            break
                    except OSError:
                        break
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        os.close(master)


def worker_sample(home, project):
    """Time the installed commands with a local endpoint and no real model."""
    from coding_agent.native_sandbox import NativeSandbox

    received = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            started = monotonic()
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            message = next(m for m in reversed(request["messages"]) if m["role"] == "user")
            body = json.dumps(dict(id="test", object="chat.completion", created=0, model="test", choices=[
                dict(index=0, message=dict(role="assistant", content=TEST_REPLY), finish_reason="stop")
            ])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            received.append((message["content"], started, monotonic()))

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        seed(home, project, 0, endpoint)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            sample = trial(home, project, 0, submit=True, endpoint=endpoint)
            count = sample.pop("keystrokes")
            if [message for message, *_ in received] != ["q" * count]:
                raise RuntimeError("Early typing was lost, changed or sent more than once.")
            print("TUI (ms)", sample, "keystrokes verified", count)
            start = monotonic()
            result = subprocess.run([ROOT / ".venv/bin/cipher", "run", "ping", "--output", "json"],
                                    cwd=project, env=environment(home, endpoint), stdin=subprocess.DEVNULL,
                                    check=True, capture_output=True, timeout=20)
            end = monotonic()
            if len(received) != 2 or received[-1][0] != "ping" or TEST_REPLY not in json.loads(result.stdout)["result"]:
                raise RuntimeError("CLI did not complete the local request exactly once.")
            _, requested, replied = received[-1]
            print("CLI (ms)", {"launch_to_request": round((requested - start) * 1000, 1),
                                "fixture_response": round((replied - requested) * 1000, 2),
                                "total": round((end - start) * 1000, 1)})
        finally:
            server.shutdown()
    start = monotonic()
    sandbox = NativeSandbox(project)
    try:
        sandbox.verify()
        print("Native sandbox probe (ms)", round((monotonic() - start) * 1000, 1))
    finally:
        sandbox.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=100)
    parser.add_argument("--chats", type=int, nargs="+", default=[0, 10000])
    parser.add_argument("--worker", action="store_true", help="Check local TUI and CLI delivery and native isolation.")
    parser.add_argument("--wait-for-welcome", action="store_true", help="Time Ctrl+B after the welcome screen appears.")
    args = parser.parse_args()
    if args.runs < 1 or min(args.chats) < 0:
        parser.error("Use a positive run count and nonnegative history sizes.")
    if args.worker:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project = home / "project"
            project.mkdir()
            worker_sample(home, project)
        return
    for count in args.chats:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project = home / "project"
            project.mkdir()
            seed(home, project, count)
            print(count, "chats, first launch (ms)", trial(home, project, count, wait_for_welcome=args.wait_for_welcome), flush=True)
            if not count:
                print("Local worker sample (ms)", trial(home, project, count, submit=True), flush=True)
            runs = [trial(home, project, count, wait_for_welcome=args.wait_for_welcome) for _ in range(args.runs)]
            for name in runs[0]:
                values = sorted(row[name] for row in runs)
                print(count, name, len(runs), "runs (ms), median", statistics.median(values),
                      "p95", values[math.ceil(len(values) * .95) - 1], flush=True)


if __name__ == "__main__":
    main()
