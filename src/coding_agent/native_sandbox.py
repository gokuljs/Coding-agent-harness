"""Launch Local tasks with a private filesystem view and no default network."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


class IsolationError(PermissionError):
    """A required OS restriction could not be established."""


def sandbox_path() -> str:
    return f"{sys.base_prefix}/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


# Run with an isolated interpreter rather than loading anything from the project.
_PROBE = """
import socket, sys, subprocess
from pathlib import Path
outside = Path(sys.argv[1])
marker = Path(sys.argv[2])
subprocess.run(['/bin/sh', '-c', 'echo ok > "$1"', 'probe', str(marker)], check=True)
if marker.read_text() != 'ok\\n':
    sys.exit(1)
for mode in ('rb', 'ab'):
    try:
        outside.open(mode).close()
    except OSError:
        continue
    sys.exit(2)
try:
    socket.create_connection(('127.0.0.1', int(sys.argv[3])), timeout=1).close()
except OSError:
    sys.exit(0)
sys.exit(3)
"""


class NativeSandbox:
    def __init__(self, root: Path, *, system: str = sys.platform):
        self.root = root.resolve(strict=True)
        self.system = system
        if system == "darwin":
            self.executable = "/usr/bin/sandbox-exec"
        elif system == "linux":
            self.executable = "/usr/bin/bwrap"
        else:
            raise IsolationError("Native sandboxing requires macOS or Linux.")
        if not os.access(self.executable, os.X_OK):
            raise IsolationError(f"Local command isolation requires {self.executable}.")
        self._tmp = TemporaryDirectory(prefix="cipher-home-")
        self.home = Path(self._tmp.name).resolve()
        self._verified = False

    def close(self):
        self._tmp.cleanup()

    def verify(self):
        if self._verified:
            return
        # The control file is outside both the copy and the child's scratch area.
        with TemporaryDirectory(prefix="cipher-probe-") as tmp, socket.socket() as listener:
            outside = Path(tmp).resolve() / "control"
            outside.write_text("private")
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            marker = self.home / "probe"
            argv = [sys._base_executable, "-IS", "-c", _PROBE, str(outside), str(marker),
                    str(listener.getsockname()[1])]
            command, cwd, opts = self._command(argv, self.root)
            try:
                check = subprocess.run(command, cwd=cwd, **opts, stdin=subprocess.DEVNULL,
                                       capture_output=True, timeout=8)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise IsolationError("Could not start the native sandbox.") from error
            if check.returncode or not marker.is_file():
                # Only the fixed probe runs here, before any workspace command.
                lines = check.stderr.decode("utf-8", errors="replace").splitlines()
                reason = lines[-1][:240] if lines else f"Probe exited with code {check.returncode}."
                raise IsolationError(f"Local isolation check failed. Automatic commands are disabled. {reason}")
            marker.unlink()
        self._verified = True

    def launch(self, argv, directory, **permissions):
        if not self._verified:
            raise IsolationError("Verify the sandbox before running commands.")
        return self._command(argv, directory, **permissions)

    def _command(self, argv, directory, *, network=False, read_paths=(), listen_port=None):
        directory = directory.resolve(strict=True)
        if not directory.is_relative_to(self.root):
            raise IsolationError("The working directory left the sandbox.")
        # Do not carry over host secrets, user config, agent sockets or writable caches.
        env = dict(HOME=str(self.home), TMPDIR=str(self.home), LANG="en_US.UTF-8",
                   PATH=sandbox_path(),
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0")
        paths = [Path(p) for p in ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/libexec", "/usr/share",
                                   "/usr/include", "/usr/sbin", "/usr/local/bin", "/usr/local/lib",
                                   "/bin", "/sbin", "/lib", "/lib64", "/opt/homebrew/bin",
                                   "/opt/homebrew/lib", "/opt/homebrew/opt", "/opt/homebrew/Cellar",
                                   "/etc/ld.so.cache", "/etc/alternatives")]
        if sys.base_prefix not in {"/", "/usr", "/usr/local"}:
            prefix = Path(sys.base_prefix)
            paths.append(prefix)
            # uv may invoke Python via a minor-version symlink while reporting
            # the fully resolved install as its prefix. Mount both names, never
            # the directory containing other installed versions.
            if self.system == "linux":
                alias = Path(sys._base_executable).parent.parent
                for path in (prefix.resolve(), alias):
                    if path not in paths and path.resolve() == prefix.resolve():
                        paths.append(path)
        if network:
            paths.extend(map(Path, ("/etc/hosts", "/etc/resolv.conf", "/etc/ssl", "/etc/nsswitch.conf")))
        paths.extend(read_paths)
        if self.system == "darwin":
            paths.extend(map(Path, ("/System/Library", "/Library/Developer", "/private/etc/paths", "/private/var/select/sh",
                                    "/private/etc/localtime", "/private/var/db/timezone",
                                    "/dev/null", "/dev/random", "/dev/urandom", "/dev/fd")))
            cmd = self._mac(paths, network, listen_port)
        else:
            cmd = self._linux(paths, network, directory)
        return [*cmd, *argv], directory, {"env": env, "close_fds": True}

    def _mac(self, paths, network, listen_port):
        # Parameterize paths so directory names can never change the policy.
        rules = [
            "(version 1)", "(deny default)", '(import "dyld-support.sb")',
            "(allow process-exec process-fork sysctl-read)",
            '(allow file-read-metadata (literal "/") (literal "/dev"))',
            '(allow file-write* (literal "/dev/null"))',
            '(allow file-read* file-map-executable file-write* (subpath (param "ROOT")) (subpath (param "HOME")))',
            '(allow mach-lookup (global-name "com.apple.system.logger"))',
        ]
        cmd = [self.executable, "-D", f"ROOT={self.root}", "-D", f"HOME={self.home}"]
        for index, path in enumerate(paths):
            if path.exists():
                cmd.extend(["-D", f"RO{index}={path.resolve()}"])
                rules.append(f'(allow file-read* file-map-executable (subpath (param "RO{index}")))')
        if network:
            rules.extend(["(allow network-outbound (remote ip))",
                          '(allow mach-lookup (global-name "com.apple.mDNSResponder"))'])
        if listen_port:
            rules.append(f'(allow network-bind network-inbound (local tcp "localhost:{int(listen_port)}"))')
        return [*cmd, "-p", "\n".join(rules)]

    def _linux(self, paths, network, directory):
        cmd = [self.executable, "--die-with-parent", "--unshare-all", "--cap-drop", "ALL",
               "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        if network:
            cmd.append("--share-net")
        for path in paths:
            if path.exists():
                cmd.extend(["--ro-bind", str(path), str(path)])
        for path in (self.home, self.root):
            cmd.extend(["--bind", str(path), str(path)])
        # Bubblewrap creates parent directories for binds. Prevent commands
        # from silently creating shadow files in those parents. The two
        # nested writable mounts above remain available, including TMPDIR.
        return [*cmd, "--remount-ro", "/tmp", "--remount-ro", "/", "--chdir", str(directory), "--"]
