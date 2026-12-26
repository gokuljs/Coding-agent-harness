"""Linux-only process boundary for the runner. The launcher runs with python -IS."""

import ctypes
import errno
import os
import platform
import socket
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


def private_network():
    """Move only the task event-loop thread into a fresh, loopback-only network."""
    if sys.platform != "linux" or not hasattr(os, "unshare"):
        raise PermissionError("Linux namespaces are unavailable.")
    old = os.readlink("/proc/thread-self/ns/net")
    os.unshare(os.CLONE_NEWNET)
    subprocess.run(["/usr/sbin/ip", "link", "set", "lo", "up"], check=True, timeout=5)
    network = os.readlink("/proc/thread-self/ns/net")
    if network == old or [name for _, name in socket.if_nameindex()] != ["lo"]:
        raise PermissionError("The private task network could not be verified.")
    return network


# Probe through the same executable, user, namespaces and file rules as every tool.
_PROBE = """
import errno, os, socket, subprocess, sys
from pathlib import Path
if os.getuid() == 0 or os.getppid() != 1 or [name for _, name in socket.if_nameindex()] != ['lo']:
    sys.exit(1)
try:
    socket.socket(socket.AF_UNIX).close()
except PermissionError:
    pass
else:
    sys.exit(5)
try:
    Path(sys.argv[1]).read_bytes()
except PermissionError:
    pass
else:
    sys.exit(2)
try:
    os.truncate(sys.argv[1], 1)
except OSError as error:
    if error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
        raise
else:
    sys.exit(6)
marker = Path(sys.argv[2])
subprocess.run(['/bin/sh', '-c', 'echo ok > "$1"', 'probe', str(marker)], check=True)
if marker.read_text().strip() != 'ok':
    sys.exit(3)
try:
    marker.unlink()
except PermissionError:
    sys.exit(0)
sys.exit(4)
"""


class Isolation:
    def __init__(self, root, account):
        from .feedback.execution.processes import guest_environment

        self.root = root.resolve(strict=True)
        self.account = account
        self.environment = guest_environment(account.pw_dir, account.pw_name)
        self.environment["TMPDIR"] = account.pw_dir
        self.ready = False
        self.failure_stage = None

    def verify(self):
        self.ready = False
        self.failure_stage = "network"
        self.network = private_network()
        self.failure_stage = "process"
        with tempfile.NamedTemporaryFile(dir=self.root.parent) as outside, \
                tempfile.NamedTemporaryFile(dir=self.root) as marker:
            # Ordinary file permissions must not be what stops the outside write.
            os.fchmod(outside.fileno(), 0o666)
            os.fchmod(marker.fileno(), 0o666)
            cmd = [sys.executable, "-IS", "-c", _PROBE, outside.name, marker.name]
            argv, directory, options = self._wrapped(cmd, self.root)
            result = subprocess.run(argv, cwd=directory, **options, capture_output=True,
                                    stdin=subprocess.DEVNULL, timeout=10)
            if result.returncode:
                raise PermissionError("The MicroVM process isolation probe failed.")
        self.failure_stage = None
        self.ready = True

    def launch(self, argv, directory):
        if not self.ready or self.network != os.readlink("/proc/thread-self/ns/net"):
            raise PermissionError("No verified MicroVM task network.")
        directory = directory.resolve(strict=True)
        if not directory.is_relative_to(self.root):
            raise PermissionError("Process directory must be inside the workspace.")
        return self._wrapped(argv, directory)

    def _wrapped(self, argv, directory):
        # Killing the namespace's init process reaps even detached grandchildren.
        command = [
            "/usr/bin/unshare", "--pid", "--fork", "--kill-child",
            "--mount", "--propagation", "private", "--mount-proc",
            sys.executable, "-IS", __file__, self.network,
            str(self.account.pw_uid), str(self.account.pw_gid),
            str(self.root), str(directory), *argv,
        ]
        return command, Path("/"), {"env": self.environment.copy()}


def _check(result):
    if result < 0:
        raise OSError(ctypes.get_errno(), "Could not enforce the MicroVM filesystem policy.")
    return result


def _readonly_mounts(libc, root, home):
    """Cover truncate on Landlock ABI 2 inside the command's private mount namespace."""
    # Linux mount.h and asm-generic/unistd.h on both supported architectures.
    ms_bind, mount_setattr, at_fdcwd, at_recursive, readonly = 4096, 442, -100, 0x8000, 1
    writable = (os.fsencode(root), os.fsencode(home))
    for path in writable:
        _check(libc.mount(path, path, None, ms_bind, None))

    def attributes(path, flags, add, remove):
        attr = struct.pack("=QQQQ", add, remove, 0, 0)
        _check(libc.syscall(mount_setattr, at_fdcwd, path, flags, attr, len(attr)))

    # Leave every other mount read-only. Preserve nosuid, nodev and noexec.
    attributes(b"/", at_recursive, readonly, 0)
    for path in writable:
        attributes(path, 0, 0, readonly)
    if not all(os.statvfs(path).f_flag & os.ST_RDONLY for path in ("/", root.parent, home.parent)):
        raise PermissionError("The guest filesystem is not read-only.")


def _filesystem_policy(root):
    """Prepare mounts before dropping privileges. Return the Landlock truncate bit."""
    if platform.machine() not in {"x86_64", "aarch64"}:
        raise PermissionError("Unsupported MicroVM architecture.")
    libc = ctypes.CDLL(None, use_errno=True)
    abi = _check(libc.syscall(444, None, 0, 1))
    if abi < 2:
        raise PermissionError("Landlock ABI 2 or later is required.")
    if abi == 2:
        _readonly_mounts(libc, root, Path(os.environ["HOME"]))
        return 0
    return 1 << 14


def _restrict(root, truncate):
    """Grant filesystem rights by descriptor after dropping privileges."""
    libc = ctypes.CDLL(None, use_errno=True)
    # Linux UAPI landlock.h and asm-generic/unistd.h for the two image architectures.
    create, add, restrict = 444, 445, 446
    handled = ((1 << 14) - 1) | truncate
    rules = _check(libc.syscall(create, struct.pack("=Q", handled), 8, 0))
    execute, write, read, listing = 1, 2, 4, 8
    remove_dir, remove_file, make_dir, make_file = 16, 32, 128, 256
    make_socket, make_fifo, make_link, refer = 512, 1024, 4096, 8192
    readonly = execute | read | listing
    project = readonly | write | truncate | make_dir | make_file | make_link
    scratch = project | remove_dir | remove_file | make_socket | make_fifo | refer

    def allow(path, rights, *, flags=0):
        fd = os.open(path, os.O_PATH | flags)
        try:
            _check(libc.syscall(add, rules, 1, struct.pack("=Qi", rights, fd), 0))
        finally:
            os.close(fd)

    allow(root, project)
    allow(os.environ["HOME"], scratch)
    # Generated dependencies are excluded from both uploads and writeback.
    for name in ("node_modules", ".venv"):
        try:
            allow(root / name, scratch, flags=os.O_DIRECTORY | os.O_NOFOLLOW)
        except (FileNotFoundError, NotADirectoryError):
            pass
    for path in ("/usr", "/opt", "/bin", "/lib", "/lib64", "/proc", "/etc/alternatives",
                 "/etc/fonts", "/etc/pki", "/etc/ssl"):
        if os.path.isdir(path):
            allow(path, readonly)
    for path in ("/etc/passwd", "/etc/group", "/etc/hosts", "/etc/nsswitch.conf",
                 "/etc/localtime", "/etc/ld.so.cache", "/dev/zero", "/dev/random", "/dev/urandom"):
        if os.path.exists(path):
            allow(path, read)
    allow("/dev/null", read | write | truncate)
    _check(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
    _check(libc.syscall(restrict, rules, 0))
    os.close(rules)


def _restrict_sockets():
    """Block guest-host transports that do not use the task's IP network."""
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    context = ctypes.c_void_p(lib.seccomp_init(0x7fff0000))  # SCMP_ACT_ALLOW
    if not context:
        raise PermissionError("Unable to create the guest syscall filter.")

    def deny(name, comparison=None):
        action = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
        number = lib.seccomp_syscall_resolve_name(name)
        if number < 0 or lib.seccomp_rule_add_array(context, action, number, int(comparison is not None), comparison):
            raise PermissionError("Unable to restrict the guest socket families.")

    try:
        # scmp_arg_cmp compares argument 0 (the socket domain). socketpair
        # remains available for private communication between child processes.
        families = (socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK)
        equal, greater = 4, 6
        for domain in range(max(families)):
            if domain not in families:
                deny(b"socket", struct.pack("=IIQQ", 0, equal, domain, 0))
        deny(b"socket", struct.pack("=IIQQ", 0, greater, max(families), 0))
        deny(b"io_uring_setup")
        if lib.seccomp_load(context):
            raise PermissionError("Unable to enable the guest syscall filter.")
    finally:
        lib.seccomp_release(context)


def _check_caps(status):
    fields = {key: value for key, _, value in (line.partition(":") for line in status.splitlines())}
    if any(int(fields.get(key, "1"), 16) for key in ("CapInh", "CapPrm", "CapEff", "CapAmb")):
        raise PermissionError("The guest command retained OS capabilities.")


def _supervise(child):
    # UID changes clear the parent-death signal set by unshare --kill-child.
    # Keep it on trusted PID 1. Its exit also kills detached descendants.
    while True:
        pid, status = os.wait()
        if pid == child:
            code = os.waitstatus_to_exitcode(status)
            return code if code >= 0 else 128 - code


def _exec():
    network, uid, gid, root, directory, *argv = sys.argv[1:]
    if (os.getpid() != 1 or os.readlink("/proc/self/ns/net") != network
            or int(uid) <= 0 or int(gid) <= 0):
        raise PermissionError("Refusing to launch outside the task namespaces.")
    truncate = _filesystem_policy(Path(root))
    child = os.fork()
    if child:
        sys.exit(_supervise(child))
    os.setsid()
    os.setgroups([])
    os.setgid(int(gid))
    os.setuid(int(uid))
    _check_caps(Path("/proc/self/status").read_text())
    _restrict(Path(root), truncate)
    _restrict_sockets()
    os.chdir(directory)
    os.execvpe(argv[0], argv, os.environ)


if __name__ == "__main__":
    _exec()
