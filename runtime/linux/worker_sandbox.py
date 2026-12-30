"""Apply Landlock ABI 7 and native seccomp inside a single-threaded W.

UAPI: linux/landlock.h, linux/seccomp.h, linux/filter.h. Only x86_64 is
supported. Unsupported kernels or architectures stop the worker.
"""

import ctypes as C
import errno
import os
from pathlib import Path
import platform
import stat

EXECUTE = 1 << 0
WRITE_FILE = 1 << 1
READ_FILE, READ_DIR = 1 << 2, 1 << 3
READ_ACCESS = READ_FILE | READ_DIR
# All workers restrict mutation, execution and device ioctl.
FS_HANDLED = EXECUTE | WRITE_FILE | sum(1 << bit for bit in range(4, 16))
SCRATCH_ACCESS = WRITE_FILE | sum(1 << bit for bit in (4, 5, 7, 8, 9, 10, 12, 13, 14))
BIND_TCP, CONNECT_TCP = 1, 2
SCOPE_ABSTRACT_UNIX, SCOPE_SIGNAL = 1, 2


class Ruleset(C.Structure):
    _fields_ = [("fs", C.c_uint64), ("net", C.c_uint64), ("scoped", C.c_uint64)]


class PathRule(C.Structure):
    _pack_ = 1
    _fields_ = [("access", C.c_uint64), ("fd", C.c_int32)]


class NetRule(C.Structure):
    _fields_ = [("access", C.c_uint64), ("port", C.c_uint64)]


class Instruction(C.Structure):
    _fields_ = [("code", C.c_ushort), ("yes", C.c_ubyte), ("no", C.c_ubyte), ("value", C.c_uint32)]


class Program(C.Structure):
    _fields_ = [("length", C.c_ushort), ("instructions", C.POINTER(Instruction))]


def _libc():
    if platform.machine() != "x86_64" or C.sizeof(C.c_void_p) != 8:
        raise OSError("unapproved sandbox architecture")
    library = C.CDLL(None, use_errno=True)
    library.syscall.restype = C.c_long
    library.prctl.restype = C.c_int
    return library


def _checked(result):
    if result < 0:
        number = C.get_errno()
        raise OSError(number, "worker sandbox setup failed")
    return result


def landlock_abi():
    return _checked(_libc().syscall(444, 0, 0, 1))


def session_read_paths(base, interpreter):
    """Resolve the files and trees a session worker can read after startup."""
    import ssl
    import sysconfig

    base = base.resolve(strict=True)
    stdlib = Path(sysconfig.get_path("stdlib")).resolve(strict=True)
    interpreter = Path(interpreter).resolve(strict=True)
    if not stdlib.is_relative_to(interpreter.parent.parent):
        raise ValueError("session worker standard library is outside the Python prefix")
    source = base / "python"
    if source.resolve(strict=True) != source or not source.is_dir() or not stdlib.is_dir():
        raise ValueError("invalid session worker code directory")
    cafile = Path(ssl.get_default_verify_paths().openssl_cafile)
    # glibc can use either administrator or vendor resolver configuration.
    resolver = [directory / name for directory in (Path("/etc"), Path("/usr/etc"))
                for name in ("hosts", "resolv.conf", "nsswitch.conf", "host.conf", "gai.conf")]
    files = {interpreter, cafile.resolve(strict=True)}
    for path in resolver:
        try:
            files.add(path.resolve(strict=True))
        except FileNotFoundError:
            pass
    if any(not path.is_file() for path in files):
        raise ValueError("invalid session worker read file")
    paths = files | {source, stdlib}
    state = base / "state"
    if any(path.is_relative_to(state) or state.is_relative_to(path) for path in paths):
        raise ValueError("session worker read policy overlaps retained state")
    return sorted(paths)


def seccomp_instructions(profile="worker"):
    """Classic BPF, explicitly checking audit arch and rejecting x32 ABI."""
    load, equal, greater, bitset, ret = 0x20, 0x15, 0x25, 0x45, 0x06
    allow, deny, kill = 0x7fff0000, 0x50000 | errno.EPERM, 0x80000000
    code = [(load, 0, 0, 4), (equal, 1, 0, 0xc000003e), (ret, 0, 0, kill),
            (load, 0, 0, 0), (bitset, 0, 1, 0x40000000), (ret, 0, 0, kill)]
    # Report later syscalls as absent so libc can use its older-kernel fallbacks.
    code.extend([(greater, 0, 1, 469), (ret, 0, 0, 0x50000 | errno.ENOSYS)])
    # io_uring bypasses ordinary syscall filters. Block tracing, namespace and
    # metadata mutations (not mediated by Landlock ABI 7), and group escape.
    forbidden = {101, 165, 166, 155, 161, 272, 308, 310, 311, 425, 426, 427,
                 90, 91, 92, 93, 94, 133, 259, 260, 268, 452,
                 112, 109, 250, 248, 249, 175, 176, 246, 313, 321, 323,
                 132, 235, 280, 188, 189, 190, 197, 198, 199, 200, 434, 438,
                 463, 466, 469}  # setxattrat, removexattrat, file_setattr
    if profile not in ("worker", "intake", "service", "launcher", "offline", "fetch"):
        raise ValueError("unknown sandbox profile")
    spawning = profile in ("launcher", "offline", "fetch")
    if not spawning:
        forbidden |= {57, 58, 59, 322}  # fork, vfork, execve, execveat
    if profile == "launcher":
        forbidden.remove(112)  # setsid before the child's second filter
    if profile in ("offline", "fetch"):
        forbidden |= {49, 53, 322}  # bind, socketpair, execveat
    if profile == "offline":
        forbidden |= {41, 42}
    for number in sorted(forbidden):
        code.extend([(equal, 0, 1, number), (ret, 0, 0, deny)])
    # clone3 arguments are indirect. ENOSYS lets libc use the checked clone
    # fallback for threads rather than granting an opaque clone.
    code.extend([(equal, 0, 1, 435), (ret, 0, 0, 0x50000 | errno.ENOSYS)])
    # Git spawns subprocesses. Reject namespaces and CLONE_PARENT even
    # for those jobs. Normal workers still require thread flags.
    mask = 0 if spawning else 0x10900
    code.extend([(equal, 0, 7, 56), (load, 0, 0, 16),  # clone flags
                 (0x54, 0, 0, mask),  # VM | SIGHAND | THREAD
                 (equal, 0, 3, mask),
                 (load, 0, 0, 16), (bitset, 1, 0, 0x7e028000 if spawning else 0x7e020000),
                 (ret, 0, 0, allow), (ret, 0, 0, deny)])
    # W connects its key FD before confinement; no new Unix/raw/packet
    # sockets can reach the grant/control endpoint from inside W.
    socket_block = [(load, 0, 0, 16), (equal, 2, 0, 2), (equal, 1, 0, 10),
                    (ret, 0, 0, deny), (load, 0, 0, 24), (0x54, 0, 0, 0xf),
                    (equal, 2, 0, 1), (equal, 1, 0, 2), (ret, 0, 0, deny),
                    (ret, 0, 0, allow)]
    if profile in ("launcher", "fetch"):
        socket_block = [(load, 0, 0, 16), (equal, 0, 6, 2),  # AF_INET
                        (load, 0, 0, 24), (0x54, 0, 0, 0xf), (equal, 0, 3, 1),
                        (load, 0, 0, 32), (equal, 2, 0, 0), (equal, 1, 0, 6),
                        (ret, 0, 0, deny), (ret, 0, 0, allow)]
    if profile in ("intake", "service"):
        # Only stream Unix sockets for internal RPC and G/K/R.
        unix = [(load, 0, 0, 16), (equal, 0, 5, 1), (load, 0, 0, 24),
                (0x54, 0, 0, 0xf), (equal, 0, 1, 1), (ret, 0, 0, allow), (ret, 0, 0, deny)]
        socket_block = unix + (socket_block if profile == "service" else [(ret, 0, 0, deny)])
    code.extend([(equal, 0, len(socket_block), 41), *socket_block, (ret, 0, 0, allow)])
    return code


def apply_worker_sandbox(scratch, *, read_paths=None):
    scratch = Path(scratch)
    if (not scratch.is_absolute() or scratch.is_symlink() or not scratch.is_dir()
            or scratch.resolve() != scratch):
        raise ValueError("invalid worker scratch")
    session = read_paths is not None
    rules = [(scratch, SCRATCH_ACCESS | (READ_ACCESS if session else 0))]
    rules.extend((path, READ_ACCESS) for path in read_paths or ())
    # Landlock filters ports. Per-UID nftables rules pin DNS destinations.
    confine(rules, [(CONNECT_TCP, 443), (CONNECT_TCP, 53)], "worker", restrict_reads=session)


def confine(rules, network, profile, *, restrict_reads=True):
    # Landlock ABI 7 cannot synchronize existing threads. Apply before the
    # transport/Deadline can create any thread; future threads inherit it.
    if profile not in ("offline", "fetch") and len(list(Path("/proc/self/task").iterdir())) != 1:
        raise OSError("worker must enter confinement before starting threads")
    libc = _libc()
    if _checked(libc.syscall(444, 0, 0, 1)) < 7:
        raise OSError("Landlock ABI 7 required")
    _checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
    attributes = Ruleset(FS_HANDLED | (READ_ACCESS if restrict_reads else 0), BIND_TCP | CONNECT_TCP,
                         SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL)
    ruleset = _checked(libc.syscall(444, C.byref(attributes), C.sizeof(attributes), 0))
    try:
        for path, access in rules:
            if path is None:
                continue
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                mode = os.fstat(fd).st_mode
                null = profile != "worker" and str(path) == "/dev/null" and stat.S_ISCHR(mode)
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode) or null):
                    raise ValueError("invalid worker sandbox rule target")
                rule = PathRule(access if stat.S_ISDIR(mode) else access & ~READ_DIR, fd)
                _checked(libc.syscall(445, ruleset, 1, C.byref(rule), 0))
            finally:
                os.close(fd)
        for access, port in network:
            net = NetRule(access, port)
            _checked(libc.syscall(445, ruleset, 2, C.byref(net), 0))
        _checked(libc.syscall(446, ruleset, 0))
    finally:
        os.close(ruleset)
    instructions = seccomp_instructions(profile)
    array = (Instruction * len(instructions))(*(Instruction(*row) for row in instructions))
    program = Program(len(array), array)
    # SECCOMP_SET_MODE_FILTER | TSYNC, so every future task is confined.
    result = libc.syscall(317, 1, 1, C.byref(program))
    if result != 0:
        _checked(-1 if result > 0 else result)
