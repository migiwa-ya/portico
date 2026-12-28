"""Offline ledger-to-CONNECT tests using confined children and real TLS."""

import asyncio
from base64 import b64decode, b64encode
from contextlib import redirect_stderr
from dataclasses import asdict
from email.message import Message
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from ipaddress import ip_address
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from setup.linux.tests import require_linux

require_linux()

from lanes.api import http_transport
from lanes.api.worker_http import ExactHttpRequest
from lanes.registration import configured_snapshot, source_snapshot
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico.managed_worker import receive, send
from portico.operation import CREATE, DELETE, STATUS
from portico.worker_exchange import WorkerAssignment, exchange_with_worker
from runtime.common.lane_daemon import LaneDaemon, SWEEP
from runtime.common.limits import operation_limits
from runtime.linux import bridge, egress_proxy, lane_entry
from setup.linux import verify_review
from presets.colab import colab_policy as policy
from presets.colab.colab_origin import ColabOrigin, ColabSessions, session_key
from runtime.linux.identity import peer_uid
from runtime.linux.worker_sandbox import landlock_abi
from presets.colab.tests.test_colab_lane import ACCESS, CPU, KEY, FakeColab
from setup.linux.tests.install_support import colab_settings
from setup.linux.tests.support import LANE_UID, ROOT
from .test_egress_proxy import NAME, OTHER, PUBLIC, egress_settings, stream


MCP = "colaboratory.googleapis.com"
OAUTH = "oauth2.googleapis.com"
# Only the address mapping and PID 1 identity are emulated. The child enters
# the actual production seccomp and Landlock policies, with a fixture port.
CHILD = """
import json, os, pathlib, socket, ssl, sys
base = pathlib.Path(__file__).parent
fixture = json.loads((base / 'fixture.json').read_bytes())
sys.path.insert(0, fixture['source'])
from lanes.api import http_transport
from lanes.registration import configured_snapshot, source_snapshot
from runtime.linux import identity, lane_entry, worker_sandbox

mode, lane, descriptor, scratch, assignment, *extra = sys.argv[1:]
token_fd = int(extra[0]) if extra else None
expected = {int(descriptor)} | ({token_fd} if extra else set())
def fd_target(fd):
    try:
        return os.readlink(f'/proc/self/fd/{fd}')
    except FileNotFoundError:
        return None
actual = {int(fd) for fd in os.listdir('/proc/self/fd') if int(fd) > 2 and fd_target(fd)}
assert actual == expected, 'incorrect inherited descriptors'
pipe = fd_target(token_fd) if extra else None
if pipe:
    assert pipe.startswith('pipe:')
    assert os.readlink('/proc/self/fd/2').endswith('workers.log')

identity.peer_uid = lambda channel: 0
original_rule = worker_sandbox.NetRule
worker_sandbox.NetRule = lambda rights, port: original_rule(rights, fixture['port'])
original_paths = worker_sandbox.session_read_paths
worker_sandbox.session_read_paths = lambda *args: (
    *original_paths(*args), pathlib.Path(fixture['source']), base / 'trusted.pem')
original_sandbox = worker_sandbox.apply_worker_sandbox
def sandbox(*args, **kwargs):
    if pipe:
        assert fd_target(token_fd) != pipe, 'token pipe still open at confinement'
    original_sandbox(*args, **kwargs)
    try:
        (base / 'state/sessions/colab-gpu/ledger.sqlite3').read_bytes()
    except PermissionError:
        pass
    else:
        raise AssertionError('ledger readable from a child')
    try:
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except PermissionError:
        pass
    else:
        raise AssertionError('child can open a control socket')
    print(f'fixture_boundary mode={mode} token_pipe={bool(pipe)}', file=sys.stderr)
worker_sandbox.apply_worker_sandbox = sandbox

def context():
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(base / 'trusted.pem')
    return tls
http_transport._tls_context = context
original_dial = http_transport._dial
def dial(addresses, source, remaining, observe):
    mapped = []
    for family, kind, protocol, label, endpoint in addresses:
        host, port = endpoint
        assert host in {'127.0.0.1', '127.0.0.2'} and port == 443, 'unreviewed address'
        mapped.append((family, kind, protocol, label, (host, fixture['port'])))
    return original_dial(mapped, source, remaining, observe)
http_transport._dial = dial
def reject_dns(*_args, **_kwargs):
    print('fixture_unpinned_dial', file=sys.stderr)
    raise AssertionError('the Colab child must use numerical endpoints')
http_transport._connect_tcp = reject_dns

config = fixture['runtime']
snapshot = configured_snapshot(source_snapshot(), {'colab-gpu': config})
lane_entry.work(base, lane, config, snapshot, int(descriptor), pathlib.Path(scratch),
                assignment, lookup=mode == 'origin-lookup', token_fd=token_fd)
"""


def certificates(path):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=path, check=True, capture_output=True, timeout=15)

    for ca in ("trusted", "unknown"):
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                "-subj", f"/CN=Portico test {ca}", "-keyout", ca + ".key", "-out", ca + ".pem")
    for leaf, ca, names in (("valid", "trusted", (NAME, MCP, OAUTH)),
                            ("wrong", "trusted", (OTHER,)), ("untrusted", "unknown", (NAME,))):
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + names[0],
                "-addext", "subjectAltName=" + ",".join("DNS:" + name for name in names),
                "-keyout", leaf + ".key", "-out", leaf + ".csr")
        openssl("x509", "-req", "-in", leaf + ".csr", "-CA", ca + ".pem", "-CAkey", ca + ".key",
                "-CAcreateserial", "-days", "2", "-copy_extensions", "copy", "-out", leaf + ".pem")


class FixtureMcp(FakeColab):
    def __init__(self, root):
        super().__init__(root)
        self.names = []
        self.lookup_hold = None

    def tool(self, tool, args):
        if tool == "get_runtime" and self.lookup_hold is not None:
            entered, release = self.lookup_hold
            entered.set()
            release.wait(5)
        payload, status = super().tool(tool, args)
        if tool == "get_runtime" and status == 200 and isinstance(payload, dict):
            runtime = payload["runtime"]
            if "connectionInfo" in runtime:
                name = self.names.pop(0) if self.names else NAME
                runtime["connectionInfo"]["url"] = f"https://{name}/"
                if "wrong_runtime" in self.modes:
                    runtime["name"] += "-wrong"
        return payload, status


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        self.exchange()

    def do_GET(self):
        self.exchange()

    def do_PUT(self):
        self.exchange()

    def exchange(self):
        headers = {name.lower(): value for name, value in self.headers.items()}
        body = self.rfile.read(int(headers.get("content-length", "0")))
        self.server.requests.append((self.command, self.path, headers, body))
        self.assert_header_scope(headers)
        receipt = []
        request = SimpleNamespace(method=self.command, url=f"https://{headers['host']}{self.path}",
                                  headers=tuple(headers.items()), body=body)
        authorized = SimpleNamespace(request=request, public_only=True,
                                     receipt=lambda status, fields: receipt.append((status, fields)))
        fake = self.server.fake
        if self.path == "/fixture":
            result, status, fields = b"ok", 200, Message()
        elif headers["host"] == OAUTH:
            result = json.dumps({"access_token": ACCESS, "token_type": "Bearer", "expires_in": 300}).encode()
            status, fields = 200, Message()
        else:
            result = fake.mcp(authorized) if headers["host"] == MCP else fake.jupyter(authorized)
            (status, fields), = receipt
        if self.command == "PUT" and self.server.drop_put_response:
            return
        self.send_response(status)
        for name, value in fields.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        try:
            self.wfile.write(result)
        except OSError:
            # Expired or cancelled lookup closed its end of TLS.
            pass

    def assert_header_scope(self, headers):
        assert "portico-connect-token" not in headers
        if self.server.fixed:
            assert headers["host"] in {MCP, OAUTH}
            if headers["host"] == MCP and self.path != "/fixture":
                assert headers["authorization"] == "Bearer " + ACCESS
                assert headers["x-goog-user-project"] == "fixture-project"
        else:
            assert headers["host"] == NAME


class ColabOriginTests(TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("openssl") is None or landlock_abi() < 7:
            from unittest import SkipTest
            raise SkipTest("OpenSSL and Landlock ABI 7 required")
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.certs = Path(directory.name)
        certificates(cls.certs)

    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        for relative in ("jobs/colab-gpu", "run/keys", "python"):
            (self.base / relative).mkdir(parents=True)
        self.fake = FixtureMcp(self.base / "runtime")
        self.logs = self.enterContext(redirect_stderr(StringIO()))
        self.worker_logs = self.base / "workers.log"
        self.now = time()
        self.sni = []
        self.leaf = "valid"
        self.tcp = self.enterContext(stream(socket.AF_INET, ("127.0.0.1", 0)))
        self.control = self.enterContext(stream(socket.AF_UNIX, str(policy.control_path(self.base))))
        self.fixed = self.tls_server(("127.0.0.2", self.tcp.getsockname()[1]), fixed=True)
        self.upstream = self.tls_server(("127.0.0.1", 0), fixed=False)
        self.controls = []
        self.connect_frames = []
        self.resolved = []
        parse_connect = egress_proxy.connect_request

        def capture_connect(frame, policy):
            self.connect_frames.append(frame)
            return parse_connect(frame, policy)

        self.enterContext(patch.object(egress_proxy, "connect_request", side_effect=capture_connect))
        self.start_proxy()
        self.addCleanup(self.stop_proxy)

        runtime = egress_settings(self.base)["accounts"]["colab-gpu"]
        runtime["seats"][CPU]["state"] = "enabled"
        runtime["sessions"]["seats"][CPU]["create_enabled"] = True
        runtime["credential_headers"] = {"x-goog-user-project": "fixture-project"}
        runtime.update(uid=LANE_UID, callers={str(LANE_UID + 1): {"seats": list(runtime["seats"])}}, image_limit=0,
                       response_limit=128 * 1024, output_limit=96 * 1024, maximum_seconds=10,
                       interpreter=str(Path(sys.executable).resolve()),
                       fixed_addresses={MCP: ["127.0.0.2"], OAUTH: ["127.0.0.2"]})
        self.runtime = runtime
        self.snapshot = configured_snapshot(source_snapshot(), {"colab-gpu": runtime})
        child = self.base / "child.py"
        child.write_text(CHILD)
        shutil.copyfile(self.certs / "trusted.pem", self.base / "trusted.pem")
        (self.base / "fixture.json").write_text(json.dumps(dict(
            runtime=runtime, source=str(ROOT), port=self.tcp.getsockname()[1])))

        self.transitions = []
        self.before_worker = None
        self.revoke_failure = False
        self.active = None
        from lanes.api.google_oauth import OAUTH_SHAPE
        row = {
            "credential_shape": OAUTH_SHAPE, "lane": "colab-gpu", "uid": runtime["uid"], "credential_format": runtime["credential_format"],
            "shape": "op", "cgroup": "/system.slice/fixture-colab.service", "binding": runtime["binding"],
        }

        def authenticate(channel):
            self.assertEqual(peer_uid(channel), os.geteuid())
            return runtime["uid"]

        self.bridge = bridge.Bridge([row], SimpleNamespace(authenticate=authenticate), lambda _row, _expires: (KEY, None))
        key = self.enterContext(stream(socket.AF_UNIX, str(self.base / bridge.KEY_SOCKET)))
        key.setblocking(True)
        self.key_stop = Event()

        def serve_key():
            key.settimeout(0.1)
            while not self.key_stop.is_set():
                try:
                    channel, _ = key.accept()
                except TimeoutError:
                    continue
                self.bridge.handle(channel, "key")

        key_thread = Thread(target=serve_key, daemon=True)
        key_thread.start()
        self.addCleanup(self.stop_key, key_thread)

        def launch(assignment, uid, channel, scratch, **options):
            self.assertIsNone(self.active)
            self.assertEqual(uid, os.geteuid() if options.get("lookup") else runtime["uid"])
            self.bridge.transition(runtime["uid"], "control", b"G", assignment)
            self.active = assignment
            self.transitions.append(("grant", assignment, options.get("lookup", False)))
            if self.before_worker is not None:
                self.before_worker(options)
            if self.origin.control.channel is not None:
                self.origin.control.channel.set_inheritable(True)
            original = subprocess.Popen

            def popen(args, **kwargs):
                token = options.get("token")
                if token is not None:
                    self.assertNotIn(token, repr(args) + repr(kwargs["env"]))
                return original(args, **kwargs)

            with (self.worker_logs.open("ab") as log, patch.object(lane_entry, "__file__", str(child)),
                  patch.object(subprocess, "Popen", side_effect=partial(popen, stderr=log))):
                return lane_entry._spawn_worker(runtime["interpreter"], "colab-gpu", assignment, channel,
                                                scratch, **options)

        def revoke(assignment):
            self.assertIs(self.active, assignment)
            if self.revoke_failure:
                raise OSError("fixture failed to revoke lease")
            self.bridge.transition(runtime["uid"], "control", b"R", assignment)
            self.transitions.append(("revoke", assignment, False))
            self.active = None

        self.enterContext(patch("presets.colab.colab_origin.socket_metadata"))
        self.enterContext(patch("presets.colab.colab_origin.peer_uid", return_value=0))
        self.origin = ColabOrigin(self.base, launch, revoke, observe=egress_proxy.record)
        self.addCleanup(self.origin.control.close)
        self.daemon = LaneDaemon("colab-gpu", runtime["uid"], runtime["callers"],
                                 launch=self.origin.launch, validate=lambda _: None,
                                 maximum_seconds=10, peer_uid=lambda _: self.request_uid,
                                 snapshot=self.snapshot, base=self.base, runtime=runtime,
                                 session_factory=partial(ColabSessions, origin=self.origin, clock=lambda: self.now))

    def stop_key(self, thread):
        self.key_stop.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())

    def tls_server(self, address, *, fixed):
        contexts = {}
        for leaf in ("valid", "wrong", "untrusted"):
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.certs / (leaf + ".pem"), self.certs / (leaf + ".key"))
            contexts[leaf] = context

        def sni(secure, name, _context):
            self.sni.append((fixed, name))
            if not fixed:
                secure.context = contexts[self.leaf]

        contexts["valid"].set_servername_callback(sni)

        class Server(ThreadingHTTPServer):
            def get_request(server):
                raw, peer = super().get_request()
                try:
                    raw.settimeout(3)
                    secure = contexts["valid"].wrap_socket(raw, server_side=True, do_handshake_on_connect=False)
                    return secure, peer
                except BaseException:
                    raw.close()
                    raise

            def handle_error(server, request, address):
                if not isinstance(sys.exception(), (ssl.SSLError, TimeoutError, BrokenPipeError)):
                    super().handle_error(request, address)

        server = Server(address, Handler)
        server.drop_put_response = False
        server.fake, server.fixed, server.requests = self.fake, fixed, []
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def start_proxy(self):
        async def resolve(name):
            self.resolved.append(name)
            return (PUBLIC,)

        async def connect(addresses):
            self.assertEqual(addresses, (PUBLIC,))
            channel = socket.socket()
            channel.setblocking(False)
            await asyncio.get_running_loop().sock_connect(channel, self.upstream.server_address)
            return channel

        self.proxy = egress_proxy.Proxy(os.getuid(), (), ("127.0.0.2",), policy=policy.colab_policy(),
                                         resolver=resolve, connector=connect)
        command = self.proxy.permissions.control

        def capture(owner, message):
            self.controls.append(message)
            return command(owner, message)

        self.proxy.permissions.control = capture
        ready = Event()

        async def serve():
            self.loop = asyncio.get_running_loop()
            self.proxy_task = asyncio.current_task()
            ready.set()
            try:
                await self.proxy.serve(self.tcp, self.control)
            except asyncio.CancelledError:
                pass

        self.proxy_thread = Thread(target=lambda: asyncio.run(serve()), daemon=True)
        self.proxy_thread.start()
        self.assertTrue(ready.wait(2))

    def stop_proxy(self):
        if self.proxy_thread.is_alive():
            self.loop.call_soon_threadsafe(self.proxy_task.cancel)
            self.proxy_thread.join(3)
            self.assertFalse(self.proxy_thread.is_alive())

    def start_request(self, action, *, seconds=8, uid=None):
        preset = self.snapshot.seats[CPU].preset
        limits = operation_limits(self.runtime, preset, action)
        assignment = WorkerAssignment(self.snapshot.generation, uuid4().hex, "colab-gpu", "colab", action, CPU,
                                      monotonic() + seconds, *limits, uuid4().hex)
        self.request_uid = LANE_UID + 1 if uid is None else uid
        client, server = socket.socketpair()

        def serve():
            self.daemon.serve_peer(server)
            self.origin.flush_revocations()

        thread = Thread(target=serve, daemon=True)
        thread.start()
        return assignment, client, thread

    def call(self, action, inputs=None, *, seconds=8, on_mutation=None):
        assignment, client, thread = self.start_request(action, seconds=seconds)
        try:
            with client:
                payload = {"operation": action, "model": CPU, "input": inputs or {}}
                return exchange_with_worker(client, assignment, payload, keep_request_open=True,
                                            on_mutation=on_mutation, snapshot=self.snapshot).result
        finally:
            thread.join(5)
            self.assertFalse(thread.is_alive(), self.logs.getvalue())

    def failure(self, code, action, inputs=None, **options):
        with self.assertRaises(ProviderFailure) as caught:
            self.call(action, inputs, **options)
        self.assertEqual(caught.exception.code, code, self.worker_logs.read_text())

    def create(self):
        return self.call(CREATE, {"client_request_id": str(uuid4())})["session_id"]

    def download(self, session):
        return {"session_id": session, "path": "content/output", "offset": 0, "length": 5}

    def upload(self, session):
        return {"session_id": session, "path": "content/output", "transfer_id": str(uuid4()),
                "index": 1, "data_base64": b64encode(b"hello").decode(), "final": True}

    def ready_file(self):
        (self.fake.root / "content/output").write_bytes(b"hello")
        return self.create()

    def sweep(self):
        assignment, client, thread = self.start_request(SWEEP, uid=self.runtime["uid"])
        with client:
            send(client, {"assignment": asdict(assignment), "payload": {}}, assignment.expires_at)
            self.assertEqual(receive(client, assignment.expires_at), {"error": None})
        thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_ledger_lookup_upload_download_and_fd_boundary(self):
        session = self.create()
        with (self.base / "state/sessions/colab-gpu/ledger.sqlite3").open("rb") as ledger:
            os.set_inheritable(ledger.fileno(), True)
            mutations = []
            self.assertEqual(self.call("colab.upload", self.upload(session),
                                       on_mutation=lambda: mutations.append(True))["bytes_received"], 5)
            self.assertEqual(mutations, [True])
            result = self.call("colab.download", self.download(session))
        self.assertEqual(b64decode(result["data_base64"]), b"hello")
        self.assertEqual([value for op, value in self.fake.calls if op == "get_runtime"],
                         [{"name": "runtimes/" + session}] * 3)
        actions = [message["op"] for message in self.controls]
        self.assertEqual(actions, ["issue_token", "approve", "issue_token", "revoke_token",
                                   "issue_token", "revoke_token"])
        approval = self.controls[1]
        self.assertEqual((approval["session_id"], approval["name"]), (session_key(session), NAME))
        self.assertLessEqual(approval["expires"], monotonic() + 60)
        self.assertEqual(self.resolved, [NAME, NAME])
        self.assertEqual([name for fixed, name in self.sni if not fixed], [NAME, NAME])
        self.assertTrue({MCP, OAUTH} <= {name for fixed, name in self.sni if fixed})
        self.assertEqual([request[2]["host"] for request in self.upstream.requests], [NAME, NAME])
        tokens = [request["token"] for request in self.controls if request["op"] == "revoke_token"]
        self.assertEqual(len(set(tokens)), 2)
        self.assertFalse(self.proxy.permissions.tokens)
        logs = self.worker_logs.read_text() + self.logs.getvalue()
        local_frames = repr(self.controls) + repr(self.connect_frames)
        oauth = json.loads(KEY)
        for secret in (oauth["client_id"], oauth["client_secret"], oauth["refresh_token"], ACCESS):
            self.assertNotIn(secret, logs + local_frames + repr(self.upstream.requests))
        for secret in self.fake.tokens:
            self.assertNotIn(secret, logs + local_frames)
        self.assertEqual(len(self.connect_frames), len(tokens))
        for token in tokens:
            self.assertNotIn(token, logs + repr(self.fixed.requests) + repr(self.upstream.requests))
        self.assertNotIn("fixture_unpinned_dial", logs)
        self.assertEqual(logs.count("mode=origin-lookup token_pipe=False"), 1)
        self.assertEqual(logs.count("mode=worker token_pipe=True"), 2)
        for grant, revoke in zip(self.transitions[::2], self.transitions[1::2], strict=True):
            self.assertEqual((grant[0], revoke[0], grant[1]), ("grant", "revoke", revoke[1]))
        grants = [(job, lookup) for event, job, lookup in self.transitions if event == "grant"]
        self.assertEqual([(job.operation, lookup) for job, lookup in grants], [
            (self.snapshot.seats[CPU].preset.sessions.create, False),
            (self.snapshot.seats[CPU].preset.sessions.keepalive, False),
            ("colab.worker-upload", True), ("colab.worker-upload", False), ("colab.worker-download", False),
        ])
        lookup, worker = [job for job, _ in grants if job.operation == "colab.worker-upload"]
        self.assertEqual(lookup.expires_at, worker.expires_at)
        self.assertNotEqual(lookup.lease, worker.lease)

    def test_unauthorized_input_cannot_create_approval(self):
        session = self.ready_file()
        self.failure(ErrorCode.NOT_FOUND_OR_FORBIDDEN, "colab.download",
                     self.download(self.daemon._sessions.prefix + uuid4().hex))
        self.failure(ErrorCode.INVALID_REQUEST, "colab.download",
                     {**self.download(session), "reference": "runtimes/untrusted"})
        for mode in ("connection_reflect", "wrong_runtime"):
            with self.subTest(mode=mode):
                self.fake.modes = {mode}
                self.failure(ErrorCode.UPSTREAM_FAILURE, "colab.download", self.download(session))
        self.assertEqual([message["op"] for message in self.controls], ["issue_token"] * 2)
        self.assertFalse(self.resolved)

    def test_allocation_mismatch_revokes_and_requeries(self):
        session = self.ready_file()
        self.fake.names.extend((NAME, OTHER))
        self.failure(ErrorCode.UPSTREAM_FAILURE, "colab.download", self.download(session))
        self.assertFalse(self.resolved)
        self.assertEqual(self.controls[-1], {"op": "revoke_session", "session_id": session_key(session)})
        self.assertNotIn(session_key(session), self.proxy.permissions.approvals)
        self.assertEqual(b64decode(self.call("colab.download", self.download(session))["data_base64"]), b"hello")
        self.assertEqual([control["name"] for control in self.controls if control["op"] == "approve"], [NAME, NAME])
        self.fake.names.append(OTHER)
        mutations = []
        self.failure(ErrorCode.UPSTREAM_FAILURE, "colab.upload", self.upload(session),
                     on_mutation=lambda: mutations.append(True))
        self.assertEqual(mutations, [])
        self.assertEqual(self.resolved, [NAME])
        self.assertEqual([request[0] for request in self.upstream.requests], ["GET"])
        self.assertNotIn(session_key(session), self.proxy.permissions.approvals)

    def test_tls_rejects_wrong_hostname_and_unknown_ca(self):
        session = self.ready_file()
        for leaf in ("wrong", "untrusted"):
            with self.subTest(leaf=leaf):
                self.leaf = leaf
                self.failure(ErrorCode.UPSTREAM_FAILURE, "colab.download", self.download(session))
        self.assertEqual([name for fixed, name in self.sni if not fixed], [NAME, NAME])
        self.assertFalse(self.upstream.requests)
        self.assertEqual(len([item for item in self.controls if item["op"] == "approve"]), 1)

    def test_restart_reauthorizes_after_control_eof(self):
        session = self.ready_file()
        self.call("colab.download", self.download(session))
        self.stop_proxy()
        self.start_proxy()
        self.call("colab.download", self.download(session))
        self.assertEqual(len([item for item in self.controls if item["op"] == "approve"]), 2)

    def test_missing_reply_after_put_leaves_outcome_unknown(self):
        session = self.create()
        self.upstream.drop_put_response = True
        mutations = []
        self.failure(ErrorCode.OUTCOME_UNKNOWN, "colab.upload", self.upload(session),
                     on_mutation=lambda: mutations.append(True))
        self.assertEqual(mutations, [True])
        self.assertEqual([request[0] for request in self.upstream.requests], ["PUT"])

    def test_proxy_loss_after_token_and_fixed_operations(self):
        session = self.ready_file()

        def stop(options):
            if options.get("token") is not None:
                self.stop_proxy()
                self.tcp.close()
                self.control.close()

        self.before_worker = stop
        mutations = []
        self.failure(ErrorCode.UPSTREAM_FAILURE, "colab.upload", self.upload(session),
                     on_mutation=lambda: mutations.append(True))
        self.assertEqual(mutations, [])
        self.assertFalse(self.upstream.requests)
        self.failure(ErrorCode.UPSTREAM_FAILURE, "colab.download", self.download(session))
        self.assertEqual(self.call(STATUS, {"session_id": session})["state"], "ready")
        self.assertEqual(self.call("colab.exec", {"session_id": session, "code": "print('ok')",
                                                "timeout_s": 1})["stdout"], "ok\n")
        (self.fake.root / "content/job.py").write_text("print('job')\n")
        key = str(uuid4())
        self.call("colab.job.start", {"session_id": session, "client_request_id": key,
                                    "script_path": "content/job.py"})
        self.failure(ErrorCode.UPSTREAM_FAILURE, "colab.job.status", {"session_id": session, "job_id": key})
        self.assertEqual(self.call(DELETE, {"session_id": session})["state"], "deleted")
        next_session = self.create()
        self.assertNotEqual(next_session, session)
        self.now += 61
        self.sweep()
        self.assertNotIn("runtimes/" + next_session, self.fake.runtimes)
        self.assertNotIn("fixture_unpinned_dial", self.worker_logs.read_text())

    def test_lookup_deadline_and_cancel_revoke_lease(self):
        session = self.ready_file()
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                entered, release = self.fake.lookup_hold = Event(), Event()
                assignment, client, thread = self.start_request("colab.download", seconds=3 if cancel else 1)
                payload = {"operation": "colab.download", "model": CPU, "input": self.download(session)}
                try:
                    with client:
                        if cancel:
                            send(client, {"assignment": asdict(assignment), "payload": payload}, assignment.expires_at)
                            self.assertTrue(entered.wait(2))
                        else:
                            with self.assertRaises(ProviderFailure) as caught:
                                exchange_with_worker(client, assignment, payload, keep_request_open=True,
                                                     snapshot=self.snapshot)
                            self.assertEqual(caught.exception.code, ErrorCode.REQUEST_TIMEOUT)
                finally:
                    thread.join(3)
                    release.set()
                    self.fake.lookup_hold = None
                self.assertTrue(entered.is_set())
                self.assertFalse(thread.is_alive())
                self.assertFalse(self.bridge.grants)
                self.assertFalse(self.proxy.permissions.approvals)
        self.call("colab.download", self.download(session))

    def test_delete_and_expiry_revoke_approval(self):
        session = self.ready_file()
        self.now -= 10  # Admission retains the ledger's latest observed wall clock.
        self.call("colab.download", self.download(session))
        approval = next(item for item in self.controls if item["op"] == "approve")
        self.assertLessEqual(approval["expires"], monotonic() + 60)
        self.now += 10
        self.assertEqual(self.call(DELETE, {"session_id": session})["state"], "deleted")
        self.assertNotIn(session_key(session), self.proxy.permissions.approvals)
        session = self.create()
        self.call("colab.download", self.download(session))
        self.now += 61
        self.sweep()
        self.assertNotIn(session_key(session), self.proxy.permissions.approvals)
        self.assertNotIn("runtimes/" + session, self.fake.runtimes)

    def test_failed_lookup_revocation_cools_the_shared_slot(self):
        session = self.ready_file()
        # Complete first-use warmup so the next exec exercises the shared slot directly.
        self.assertEqual(self.call("colab.exec", {"session_id": session, "code": "print('ok')",
                                                 "timeout_s": 1})["stdout"], "ok\n")
        self.revoke_failure = True
        self.failure(ErrorCode.CREDENTIAL_UNAVAILABLE, "colab.download", self.download(session))
        self.assertFalse(self.proxy.permissions.approvals)
        started = len(self.transitions)
        self.failure(ErrorCode.CREDENTIAL_UNAVAILABLE, "colab.exec",
                     {"session_id": session, "code": "print('ok')", "timeout_s": 1})
        self.assertEqual(len(self.transitions), started)
        expires = self.active.expires_at
        self.active = None  # The fixture no longer has a running worker.
        self.revoke_failure = False
        with patch("runtime.common.worker_supervisor.monotonic", return_value=expires), \
                patch("runtime.linux.bridge.monotonic", side_effect=lambda: max(expires, monotonic())):
            self.call("colab.exec", {"session_id": session, "code": "print('ok')", "timeout_s": 1})
        self.assertEqual([event for event, _, _ in self.transitions[started:]], ["grant", "revoke"])

    def test_without_injection_public_direct_and_connected_fd(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(self.certs / "trusted.pem")
        public = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (str(PUBLIC), 443))]
        dial = http_transport._dial

        def loopback(addresses, source, remaining, observe):
            self.assertEqual(addresses, public)
            return dial([(socket.AF_INET, socket.SOCK_STREAM, 0, "", self.upstream.server_address)],
                        source, remaining, observe)

        def request(lane, host):
            return SealedRequest(lane, "GET", f"https://{host}/fixture", (), b"", 3, 1024,
                                 Deadline(monotonic() + 3))

        transport = http_transport.UrllibTransport()
        with (patch.object(http_transport, "_tls_context", return_value=context),
              patch.object(http_transport, "getaddrinfo", return_value=public) as resolve,
              patch.object(http_transport, "_dial", side_effect=loopback)):
            direct = ExactHttpRequest(request("colab-gpu", NAME), (), public_only=True)
            self.assertEqual(transport.send(direct), b"ok")
            resolve.assert_called_once_with(NAME, 443, type=socket.SOCK_STREAM)
            resolve.reset_mock()
            channel = socket.create_connection(self.fixed.server_address, timeout=3)
            self.assertEqual(transport.send(ExactHttpRequest(request("fixture", MCP), ()),
                                            connected_socket=channel), b"ok")
            resolve.assert_not_called()
            self.assertEqual(channel.fileno(), -1)
        self.assertFalse(self.connect_frames)


class ReviewTests(TestCase):
    def test_cpu_enabled_only_with_reviewed_proxy_and_fixed_addresses(self):
        with TemporaryDirectory() as directory:
            settings = egress_settings(Path(directory))
            seats = settings["accounts"]["colab-gpu"]["seats"]
            seats[CPU]["state"] = "enabled"
            files = verify_review.approved_files(settings)
            configs = json.loads(files["lane-runtime.json"][1])
            self.assertEqual(configs["colab-gpu"]["fixed_addresses"], {
                host: settings["lane_addresses"][host + ":443"] for host in (MCP, OAUTH)})
            self.assertFalse(any("fixed_addresses" in row for lane, row in configs.items() if lane != "colab-gpu"))
            self.assertIn("colab-gpu", json.loads(files["enabled-lanes.json"][1]))
            self.assertIn(Path("presets/colab/colab_origin.py"), dict(verify_review.package_files()))
            for bad in (None, [], ["google.invalid"], ["127.0.0.1"]):
                with self.subTest(addresses=bad):
                    with self.assertRaises(ValueError):
                        addresses = {**settings["lane_addresses"], OAUTH + ":443": bad}
                        verify_review.approved_files({**settings, "lane_addresses": addresses})

    def test_gpu_seat_can_be_enabled_with_reviewed_proxy_while_cpu_is_pending(self):
        with TemporaryDirectory() as directory:
            for seat in ("colab-t4", "colab-l4", "colab-a100"):
                with self.subTest(seat=seat):
                    settings = colab_settings(Path(directory), enabled=False)
                    account = settings["accounts"]["colab-gpu"]
                    account["seats"][seat]["state"] = "enabled"
                    account["sessions"]["seats"][seat]["create_enabled"] = True
                    files = verify_review.approved_files(settings)
                    runtime = json.loads(files["lane-runtime.json"][1])["colab-gpu"]
                    self.assertIn("colab-gpu", json.loads(files["enabled-lanes.json"][1]))
                    self.assertEqual(runtime["seats"][CPU]["state"], "pending-verification")
                    self.assertEqual(runtime["seats"][seat]["state"], "enabled")
                    self.assertTrue(runtime["sessions"]["seats"][seat]["create_enabled"])
                    self.assertEqual(set(runtime["fixed_addresses"]), {MCP, OAUTH})
