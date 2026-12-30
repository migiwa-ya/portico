import errno
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from runtime.linux.artifacts import ENV
from runtime.linux.worker_sandbox import landlock_abi, seccomp_instructions
from tests import require_presets
from setup.linux.tests.support import ROOT


PROBE = r'''
import ctypes, errno, fcntl, json, os, pathlib, socket, sys, threading
from runtime.linux.worker_sandbox import apply_worker_sandbox
scratch, outside, mode = sys.argv[1:]
scratch = pathlib.Path(scratch)
if mode in ('tcp', 'resolver'):
    # Establish socket creation before restriction, so an outer socket ban is
    # an explicit error and can never be mistaken for a Landlock denial.
    tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
if mode == 'resolver':
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as control:
        control.settimeout(1)
        tcp53_before = control.connect_ex(('127.0.0.1', 53))
        assert tcp53_before in (0, errno.ECONNREFUSED), tcp53_before
apply_worker_sandbox(scratch)
def denied(call):
    try:
        call()
    except OSError as exc:
        assert exc.errno in (errno.EPERM, errno.EACCES), exc.errno
        return exc.errno
    raise AssertionError('operation unexpectedly allowed')
result = {}
if mode == 'api':
    (scratch / 'ok').write_text('scratch writable')
    result['write'] = denied(lambda: pathlib.Path(outside).write_text('forbidden'))
    result['truncate'] = denied(lambda: os.truncate(outside, 0))
    result['chmod'] = denied(lambda: os.chmod(outside, 0o777))
    denied(lambda: os.utime(outside))
    denied(lambda: os.kill(os.getppid(), 0))
    result['fork'] = denied(os.fork)
    result['exec'] = denied(lambda: os.execv('/usr/bin/true', ['true']))
    libc = ctypes.CDLL(None, use_errno=True)
    for number in (58, 197, 322, 463, 466, 469):
        assert libc.syscall(number, -1, 0, 0, 0, 0) == -1
        assert ctypes.get_errno() == errno.EPERM
    for number in (435, 470):
        assert libc.syscall(number, 0, 0) == -1
        assert ctypes.get_errno() == errno.ENOSYS
    result['metadata'] = denied(lambda: os.setsid())
    done = []
    thread = threading.Thread(target=lambda: done.append('thread'))
    thread.start(); thread.join()
    assert done == ['thread']
    result['thread'] = done
elif mode == 'tcp':
    result['connect'] = denied(lambda: tcp.connect(('127.0.0.1', 80)))
elif mode == 'resolver':
    for name in ('resolv.conf', 'hosts'):
        pathlib.Path('/etc', name).read_bytes()
    nsswitch = pathlib.Path('/etc/nsswitch.conf')
    try:
        nss = nsswitch.read_text()
    except FileNotFoundError:
        # openSUSE uses the vendor configuration when the admin file is absent.
        nsswitch = pathlib.Path('/usr/etc/nsswitch.conf')
        nss = nsswitch.read_text()
    result['nsswitch'] = str(nsswitch)
    result['hosts_rule'] = next((line for line in nss.splitlines() if line.startswith('hosts:')), None)
    result['addresses'] = sorted({info[4][0] for info in socket.getaddrinfo('localhost', 443)})
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        result['udp53_bytes'] = udp.sendto(b'DNS resolver probe', ('127.0.0.1', 53))
    with tcp:
        result['tcp53_before'] = tcp53_before
        result['tcp53_after'] = tcp.connect_ex(('127.0.0.1', 53))
elif mode == 'ca':
    import ssl
    result['verify_paths'] = ssl.get_default_verify_paths()._asdict()
    result['cert_store'] = ssl.create_default_context().cert_store_stats()
print(json.dumps(result))
'''


SESSION_PROBE = r'''
import ctypes, errno, importlib, json, os, socket, sys
from pathlib import Path
from lanes.api.http_transport import _tls_context
from runtime.linux.lane_entry import _confine_worker

base = Path(sys.argv[1])
target_fd = int(sys.argv[2])
key = socket.socket(fileno=int(sys.argv[3]))
lane = sys.argv[4]
directory = base / 'state/sessions' / lane
scratch = base / 'scratch'
names = ('ledger.sqlite3', 'ledger.sqlite3-wal', 'ledger.sqlite3-journal',
         'ledger.sqlite3-shm', 'initialized', 'admission.lock')
paths = [directory / name for name in names]
alias = scratch / 'ledger-link'
assert set(os.listdir(directory)) == set(names)
assert all(path.read_bytes() == b'synthetic' for path in paths)
assert alias.read_bytes() == b'synthetic'
fd = os.open(paths[0], os.O_RDWR)
os.close(fd)
hardlink = scratch / 'ledger-hardlink'
os.link(paths[0], hardlink)
assert hardlink.read_bytes() == b'synthetic'
hardlink.unlink()
pidfd = os.pidfd_open(os.getppid())
libc = ctypes.CDLL(None, use_errno=True)
assert libc.syscall(438, -1, target_fd, 0) == -1
assert ctypes.get_errno() == errno.EBADF
duplicate = libc.syscall(438, pidfd, target_fd, 0)
if duplicate >= 0:
    assert os.read(duplicate, 9) == b'synthetic'
    os.close(duplicate)
else:
    assert ctypes.get_errno() == errno.EPERM, ctypes.get_errno()

config = {'interpreter': sys.executable}
if lane == 'colab-gpu':
    config['sessions'] = {}
_confine_worker(base, lane, config, scratch)

def denied(call, allowed=(errno.EACCES, errno.EPERM)):
    try:
        call()
    except OSError as error:
        assert error.errno in allowed, error
        return
    raise AssertionError('unexpected filesystem or socket access')

for path in (base, base / 'state', directory):
    denied(lambda: os.listdir(path))
for path in [*paths, alias, Path(f'/proc/{os.getppid()}/fd/{target_fd}')]:
    denied(path.read_bytes)
    denied(lambda: os.open(path, os.O_WRONLY | os.O_TRUNC))
for path in (hardlink, base / 'python/ledger-hardlink'):
    denied(lambda: os.link(paths[0], path), (errno.EACCES, errno.EXDEV))
denied(lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
denied(lambda: os.pidfd_open(os.getppid()))
assert libc.syscall(438, pidfd, target_fd, 0) == -1
assert ctypes.get_errno() == errno.EPERM
assert libc.syscall(438, -1, target_fd, 0) == -1
assert ctypes.get_errno() == errno.EPERM
os.close(pidfd)

assert importlib.import_module('encodings.cp437').getregentry().name == 'cp437'
assert _tls_context().cert_store_stats()['x509_ca'] > 0
assert Path('/etc/hosts').read_bytes()
assert (base / 'python/lazy.py').read_text() == 'approved source'
entry = scratch / 'normal'
entry.write_text('scratch')
assert entry.read_text() == 'scratch'
assert key.recv(32) == b'synthetic credential'
print(json.dumps({'unconfined_pidfd_getfd': 'success' if duplicate >= 0 else 'EPERM'}))
'''


@skipUnless(sys.platform == "linux", "requires Linux")
class WorkerSandboxTests(TestCase):
    def test_x86_64_uapi_attribute_numbers(self):
        header = Path("/usr/include/x86_64-linux-gnu/asm/unistd_64.h")
        if not header.is_file():
            self.skipTest("requires x86_64 Linux UAPI headers")
        definitions = {line.split()[1]: line.split()[2] for line in header.read_text().splitlines()
                       if line.startswith("#define __NR_")}
        for name, number in (("removexattr", 197), ("setxattrat", 463), ("removexattrat", 466), ("file_setattr", 469)):
            with self.subTest(name=name):
                if "__NR_" + name not in definitions:
                    self.skipTest("older UAPI headers")
                self.assertEqual(definitions["__NR_" + name], str(number))

    def test_session_worker_cannot_read_or_mutate_same_uid_ledger(self):
        self.check_ledger_isolation("colab-gpu")

    def test_image_worker_cannot_read_or_mutate_same_uid_ledger(self):
        require_presets("openai_image")
        self.check_ledger_isolation("openai-image")

    def check_ledger_isolation(self, lane):
        try:
            abi = landlock_abi()
        except OSError as error:
            self.skipTest(f"Landlock ABI 7 unavailable ({error})")
        if abi < 7:
            self.skipTest(f"Landlock ABI 7 required, found {abi}")
        with TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            ledger = base / "state/sessions" / lane
            ledger.mkdir(parents=True, mode=0o700)
            scratch = base / "scratch"
            scratch.mkdir(mode=0o700)
            source = base / "python"
            source.mkdir()
            (source / "lazy.py").write_text("approved source")
            names = ("ledger.sqlite3", "ledger.sqlite3-wal", "ledger.sqlite3-journal", "ledger.sqlite3-shm",
                     "initialized", "admission.lock")
            for name in names:
                (ledger / name).write_bytes(b"synthetic")
                (ledger / name).chmod(0o600)
            (scratch / "ledger-link").symlink_to(ledger / names[0])
            with (ledger / names[0]).open("rb") as target:
                # Keep the synthetic ledger open only in the parent.
                sender, receiver = socket.socketpair()
                with sender, receiver:
                    sender.sendall(b"synthetic credential")
                    probe = subprocess.run(
                        [sys.executable, "-B", "-c", SESSION_PROBE, str(base), str(target.fileno()),
                         str(receiver.fileno()), lane], pass_fds=(receiver.fileno(),), cwd=ROOT, env=ENV,
                        capture_output=True, text=True, timeout=10)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertIn(json.loads(probe.stdout)["unconfined_pidfd_getfd"], {"success", "EPERM"})
            for name in names:
                self.assertEqual((ledger / name).read_bytes(), b"synthetic")

    def probe(self, mode):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            scratch = folder / "scratch"
            scratch.mkdir()
            outside = folder / "outside"
            outside.write_text("preserved")
            original_mode = outside.stat().st_mode & 0o7777
            result = subprocess.run([sys.executable, "-B", "-c", PROBE, str(scratch), str(outside),
                                     mode], cwd=ROOT, env=ENV if mode == "ca" else None,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(outside.read_text(), "preserved")
            self.assertEqual(outside.stat().st_mode & 0o7777, original_mode)
            if mode == "api":
                self.assertEqual((scratch / "ok").read_text(), "scratch writable")
            return result.stdout

    def test_api_write_exec_fork_metadata_denied_and_thread_allowed(self):
        value = json.loads(self.probe("api"))
        self.assertEqual(set(value), {"write", "truncate", "chmod", "fork", "exec", "metadata", "thread"})
        self.assertEqual(value["thread"], ["thread"])

    def test_tcp_port_80_denied_by_landlock(self):
        self.assertEqual(json.loads(self.probe("tcp"))["connect"], errno.EACCES)

    def test_localhost_resolution_and_resolver_transport(self):
        from ipaddress import ip_address

        result = json.loads(self.probe("resolver"))
        self.assertTrue(result["addresses"])
        self.assertTrue(all(ip_address(address).is_loopback for address in result["addresses"]))
        self.assertEqual(result["udp53_bytes"], len(b"DNS resolver probe"))
        self.assertIn(result["tcp53_after"], (0, errno.ECONNREFUSED))

    def test_default_ca_store_loads_in_confined_worker(self):
        result = json.loads(self.probe("ca"))
        self.assertGreater(result["cert_store"]["x509_ca"], 0, result)


class SeccompTests(TestCase):
    def test_bpf_handles_native_arch_x32_and_all_entrypoints(self):
        # Tiny interpreter verifies actual BPF jump targets and argument policy,
        # including syscalls a normal Python program cannot invoke safely.
        def run(number, arg0=0, arg1=0, architecture=0xc000003e, profile="worker"):
            data = {0: number, 4: architecture, 16: arg0, 24: arg1, 48: 0x1000}
            code = seccomp_instructions(profile)
            pc, accumulator = 0, 0
            while pc < len(code):
                op, yes, no, value = code[pc]
                if op == 0x20:
                    accumulator = data[value]
                elif op == 0x54:
                    accumulator &= value
                elif op == 0x25:
                    pc += yes if accumulator > value else no
                elif op in (0x15, 0x45):
                    matches = accumulator == value if op == 0x15 else bool(accumulator & value)
                    pc += yes if matches else no
                elif op == 0x06:
                    return value
                else:
                    self.fail("unknown BPF instruction")
                pc += 1
            self.fail("BPF fell through")
        allow, deny = 0x7fff0000, 0x50000 | errno.EPERM
        for profile in ("worker", "intake", "service", "launcher", "offline", "fetch"):
            for number in (197, 198, 199, 463, 466, 469):
                self.assertEqual(run(number, profile=profile), deny, (profile, number))
            for number in (464, 465, 468):
                self.assertEqual(run(number, profile=profile), allow, (profile, number))
            for number in (470, 1024):
                self.assertEqual(run(number, profile=profile), 0x50000 | errno.ENOSYS, (profile, number))
        for number in (57, 58, 59, 322, 425, 426, 427, 101, 310, 311, 109, 112):
            self.assertEqual(run(number), deny, number)
        self.assertEqual(run(56, 0x10900), allow)
        self.assertEqual(run(56, 0x100), deny)
        self.assertEqual(run(56, 0x10900 | 0x20000000), deny)
        self.assertEqual(run(435), 0x50000 | errno.ENOSYS)
        for domain in (2, 10):
            for kind in (1, 2, 0x80001, 0x80002):
                self.assertEqual(run(41, domain, kind), allow)
        for domain, kind in ((1, 1), (17, 3), (2, 3), (10, 3)):
            self.assertEqual(run(41, domain, kind), deny)
        self.assertEqual(run(0), allow)
        self.assertEqual(run(0x40000000), 0x80000000)
        self.assertEqual(run(0, architecture=0x40000003), 0x80000000)
