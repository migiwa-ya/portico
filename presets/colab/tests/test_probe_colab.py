import ast
import base64
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from email.message import Message
import hashlib
import io
import json
import os
from pathlib import Path
from queue import Queue
import signal
import ssl
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import DEFAULT, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

from presets.colab.tools import probe_colab as probe


SECRET = "Never_Publish_This_123"
RUNTIME = "runtimes/" + SECRET + "_runtime"
OTHER_RUNTIME = "runtimes/" + SECRET + "_other"
SESSION = RUNTIME + "/sessions/" + SECRET + "_session"
CALLBACK_CODE = SECRET + "_code"
SPEC = {"variant": "VARIANT_GPU", "accelerator": "T4", "shape": "SHAPE_STANDARD"}
REFRESH = SECRET + "_refresh"
ROTATED = SECRET + "_rotated"
REDIRECT = "http://127.0.0.1:12345/"
CLIENT = {"client_id": "public-client", "client_secret": SECRET, "token_uri": probe.TOKEN_URL}


class FakeResponse(io.BytesIO):
    def __init__(self, payload=None, event_stream=False, session=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        if event_stream:
            body = (b'event: message\ndata: {"method":"notifications/progress"}\n\n'
                    b'event: message\ndata: ' + body + b'\n\n')
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = "text/event-stream" if event_stream else "application/json"
        if session:
            self.headers["Mcp-Session-Id"] = session


class FakeUpstream:
    def __init__(self, case):
        self.case = case
        def schema(properties, required=()):
            result = {"type": "object", "properties": properties}
            if required:
                result["required"] = list(required)
            return result

        string = {"type": "string"}
        self.schemas = {
            "create_runtime": schema({
                "runtime": {"$ref": "#/$defs/Runtime"},
                "requestId": string, "runtimeId": string,
            }, ("runtime",)),
            "create_session": schema({
                "parent": string, "session": {"$ref": "#/$defs/Session"}, "sessionId": string,
            }, ("parent",)),
            "delete_runtime": schema({"name": string, "allowMissing": {"type": "boolean"}}, ("name",)),
            "delete_session": schema({"name": string}, ("name",)),
            "execute_code": schema({
                "code": string, "executionId": string, "runtime": string, "session": string,
            }, ("code",)),
            "get_runtime": schema({"name": string}, ("name",)),
            "get_subscription": schema({}),
            "list_runtime_specs": schema({}),
            "list_runtimes": schema({}),
            "list_sessions": schema({"parent": string}, ("parent",)),
        }
        self.schemas["create_runtime"]["$defs"] = {
            "Runtime": schema({
                "runtimeSpec": {"$ref": "#/$defs/Key"},
                "connectionInfo": {"$ref": "#/$defs/ConnectionInfo", "readOnly": True},
                "name": string, "version": string,
            }, ("runtimeSpec",)),
            "Key": schema(dict.fromkeys(SPEC, string), SPEC),
            "ConnectionInfo": schema(dict.fromkeys(("token", "expireTime", "url"), string),
                                     ("token", "expireTime", "url")),
        }
        self.schemas["create_session"]["$defs"] = {"Session": schema({"name": string})}
        self.calls = []
        self.token_forms = []
        self.runtime = None
        self.session = None
        self.fail_at = None
        self.tool_results = {}
        self.deadlines = 0
        self.eligible = True
        self.expected_spec = SPEC
        self.omit_scope = False
        self.endless_runtime = False
        self.interrupt_on_create = None

    def open(self, request, timeout):
        case = self.case
        if request.full_url == probe.TOKEN_URL:
            form = {key: values[0] for key, values in parse_qs(request.data.decode()).items()}
            self.token_forms.append(form)
            if form["grant_type"] == "authorization_code":
                case.assertEqual(form["code"], CALLBACK_CODE)
                case.assertEqual(form["client_secret"], SECRET)
                return FakeResponse({
                    "access_token": SECRET + "_access", "refresh_token": REFRESH,
                    "scope": "" if self.omit_scope else probe.SCOPE,
                })
            if len(self.token_forms) == 1:
                case.assertEqual(form["refresh_token"], REFRESH)
                case.assertEqual(form["scope"], probe.SCOPE)
                result = {"access_token": SECRET + "_access"}
                if self.omit_scope:
                    result["scope"] = ""
                return FakeResponse(result)
            case.assertEqual(form["refresh_token"], REFRESH if len(self.token_forms) == 2 else ROTATED)
            return FakeResponse({"access_token": SECRET + "_new_access", **(
                {"refresh_token": ROTATED} if len(self.token_forms) == 2 else {}
            )})

        case.assertEqual(request.full_url, probe.MCP_URL)
        headers = {key.lower(): value for key, value in request.header_items()}
        case.assertEqual(headers["authorization"], "Bearer " + SECRET + "_access")
        case.assertEqual(headers["x-goog-user-project"], "test-project")
        case.assertEqual(headers["accept"], "application/json, text/event-stream")
        body = json.loads(request.data)
        method = body["method"]
        if method == "initialize":
            self.calls.append((method, {}))
            return FakeResponse({"id": body["id"], "result": {"protocolVersion": probe.PROTOCOL}},
                                session=SECRET + "_mcp")
        case.assertEqual(headers["mcp-session-id"], SECRET + "_mcp")
        case.assertEqual(headers["mcp-protocol-version"], probe.PROTOCOL)
        if method == "notifications/initialized":
            case.assertNotIn("id", body)
            self.calls.append((method, {}))
            return FakeResponse()
        if method == "tools/list":
            self.calls.append((method, {}))
            tools = [{"name": name, "inputSchema": schema} for name, schema in self.schemas.items()]
            tools.append({"name": SECRET, "inputSchema": {"properties": {SECRET: {}}}})
            return FakeResponse({"id": body["id"], "result": {"tools": tools}})

        case.assertEqual(method, "tools/call")
        tool = body["params"]["name"]
        args = body["params"]["arguments"]
        self.calls.append((tool, args))
        if tool == self.fail_at:
            if tool == "list_sessions":
                self.fail_at = None
            result = {"isError": True, "content": [{"type": "text", "text": SECRET}]}
        elif tool == "create_runtime" and self.deadlines:
            self.deadlines -= 1
            result = {"isError": True, "content": [
                {"type": "text", "text": "DEADLINE_EXCEEDED " + SECRET}
            ]}
        elif tool in self.tool_results:
            result = self.tool_results[tool]
            if callable(result):
                result = result(args)
        else:
            payload = getattr(self, tool)(args)
            result = {"structuredContent": payload}
            if tool in {"get_subscription", "list_runtime_specs"}:
                result["content"] = [{"type": "text", "text": json.dumps(payload)}]
        return FakeResponse({"id": body["id"], "result": result}, event_stream=tool == "get_runtime")

    def get_subscription(self, args):
        return {"name": SECRET + "_subscription", "tier": "SUBSCRIPTION_TIER_PRO"}

    def list_runtime_specs(self, args):
        return {"runtimeSpecs": [
            {"key": SPEC, "eligible": self.eligible},
            {"key": {**SPEC, "accelerator": SECRET}, "eligible": True},
            {"key": {"variant": "VARIANT_CPU", "accelerator": "NONE", "shape": "SHAPE_HIGHMEM"},
             "eligible": False},
        ]}

    def create_runtime(self, args):
        self.case.assertEqual(args["runtime"], {"runtimeSpec": self.expected_spec})
        UUID(args["requestId"])
        self.runtime = RUNTIME
        if self.interrupt_on_create:
            os.kill(os.getpid(), self.interrupt_on_create)
        return {"runtime": {"name": RUNTIME}}

    def get_runtime(self, args):
        self.case.assertEqual(args, {"name": RUNTIME})
        return {"name": RUNTIME, "connectionInfo": {
            "url": "https://" + SECRET + ".prod.colab.dev:9000/" + SECRET + "?key=" + SECRET,
            "token": SECRET,
        }}

    def create_session(self, args):
        self.case.assertEqual(args, {"parent": RUNTIME})
        self.session = SESSION
        return {"name": self.session}

    def execute_code(self, args):
        self.case.assertEqual(set(args), {"session", "code", "executionId"})
        self.case.assertEqual(args["session"], SESSION)
        self.case.assertEqual(args["code"], "print(6*7)")
        UUID(args["executionId"])
        return {"stdout": "42\n", "result": SECRET, "outputTruncated": False}

    def list_sessions(self, args):
        self.case.assertEqual(args, {"parent": RUNTIME})
        return {"sessions": [{"name": self.session}] if self.session else []}

    def delete_session(self, args):
        self.case.assertEqual(args, {"name": SESSION})
        self.session = None
        return {}

    def delete_runtime(self, args):
        self.case.assertEqual(args, {"name": RUNTIME})
        if not self.endless_runtime:
            self.runtime = None
            self.session = None
        return {}

    def list_runtimes(self, args):
        self.case.assertEqual(args, {})
        return {"runtimes": [{"name": name} for name in (self.runtime, OTHER_RUNTIME) if name]}


class FakeExtendedUpstream(FakeUpstream):
    def __init__(self, case):
        super().__init__(case)
        self.url = "https://runtime-secret.zone.prod.r.colab.dev/prefix"
        self.expiry = "2099-12-31T23:59:59.123456789Z"
        self.mount_output = json.dumps({"mounted": True, "error_type": None, SECRET: SECRET})
        self.extended_failure = None
        self.http_calls = []
        self.uploads = {}
        self.polls = 0
        self.poll_delay = 0
        self.elapsed = 0
        self.poll_samples = [
            dict(lines=4, last_elapsed=2.001, alive=True, state="S", cpu_ticks=2,
                 loadavg=0.42, cpu_count=2, err_bytes=18, pid=987654321, path=probe.BACKGROUND_LOG,
                 log=SECRET, stderr=SECRET),
            dict(lines=10, last_elapsed=5.002, alive=False, state=None, cpu_ticks=None,
                 loadavg=0.41, cpu_count=2, err_bytes=18),
        ]
        self.full_download = False
        self.upload_directory = "/content"
        self.search_truncated = False
        self.working_routes = {"files"}
        self.download_directory = None
        self.download_data = b"".join(bytes([index]) * (8 * probe.MIB) for index in range(8))
        self.download_hash = hashlib.sha256(self.download_data).hexdigest()
        self.upload_hashes = []
        self.execution_ids = set()

    def get_runtime(self, args):
        result = super().get_runtime(args)
        result["connectionInfo"].update(url=self.url, expireTime=self.expiry)
        return result

    def execute_code(self, args):
        execution_id = args["executionId"]
        UUID(execution_id)
        self.case.assertNotIn(execution_id, self.execution_ids)
        self.execution_ids.add(execution_id)
        self.case.assertEqual(args["session"], SESSION)
        code = args["code"]
        if code == "print(6*7)":
            return super().execute_code(args)
        scripts = {
            probe.BACKGROUND_START: "background", probe.BACKGROUND_POLL: "poll",
            probe.BACKGROUND_CLEANUP: "cleanup",
            probe.DRIVE_MOUNT: "drive_mount", probe.DRIVE_UNMOUNT: "unmount",

        }
        if code.endswith(probe.UPLOAD_HASHES):
            stage = "verify_uploads"
            paths = ast.literal_eval(code.splitlines()[0].split(" = ", 1)[1])
        elif code.endswith(probe.LOCATE_UPLOADS):
            stage = "locate_uploads"
        elif code.endswith(probe.CREATE_DOWNLOAD):
            stage = "download_range"
            self.download_directory = ast.literal_eval(code.splitlines()[0].split(" = ", 1)[1])
        else:
            stage = scripts[code]
        if self.extended_failure == stage:
            if stage == "drive_mount":
                raise URLError(TimeoutError(SECRET))
            return {"executionError": {"message": SECRET}}
        if stage == "poll":
            self.polls += 1
            self.elapsed += self.poll_delay
            return {"stdout": json.dumps(self.poll_samples[min(self.polls, len(self.poll_samples)) - 1])}
        if stage in {"verify_uploads", "locate_uploads"}:
            self.upload_hashes = [
                hashlib.sha256(self.uploads[name]).hexdigest() if name in self.uploads else None
                for name in (probe.SMALL_FILE, probe.CHUNKED_FILE)
            ]
        if stage == "locate_uploads":
            locations = {
                name: [dict(directory=self.upload_directory, size=len(self.uploads[name]), match=True,
                            hash=digest)] if self.upload_directory and digest else []
                for name, digest in zip(probe.UPLOAD_NAMES, self.upload_hashes)
            }
            return {"stdout": json.dumps(dict(cwd="/", home="https://" + SECRET, content_exists=True,
                                              env_names=["JPY_PARENT_PID", "JUPYTER_" + "=" + SECRET],
                                              uploads=locations, search_truncated=self.search_truncated,
                                              token=SECRET))}
        if stage == "verify_uploads":
            actual = [digest if os.path.dirname(path) == self.upload_directory else None
                      for path, digest in zip(paths, self.upload_hashes)]
        stdout = {
            "background": "started", "cleanup": "cleaned",
            "drive_mount": self.mount_output, "unmount": SECRET,
            "verify_uploads": json.dumps(actual if stage == "verify_uploads" else None), "download_range": self.download_hash,
        }[stage]
        return {"stdout": stdout, "stderr": SECRET if stage in {"drive_mount", "unmount"} else ""}

    def open(self, request, timeout):
        if request.full_url in {probe.MCP_URL, probe.TOKEN_URL}:
            return super().open(request, timeout)
        self.case.assertTrue(request.full_url.startswith(self.url + "/"))
        headers = {key.lower(): value for key, value in request.header_items()}
        self.case.assertEqual(headers["x-colab-runtime-proxy-token"], SECRET)
        self.case.assertNotIn("authorization", headers)
        endpoint = request.full_url[len(self.url):]
        self.http_calls.append((request.get_method(), endpoint, headers.get("range")))
        if request.get_method() == "GET":
            return self.get_proxy(request, endpoint, headers)
        if endpoint.startswith("/api/contents/"):
            self.case.assertEqual(request.get_method(), "PUT")
            self.case.assertEqual(headers["content-type"], "application/json")
            name = endpoint.rsplit("/", 1)[1]
            stage = "upload_small" if name == probe.SMALL_FILE else "upload_chunked"
            if self.extended_failure == stage:
                raise HTTPError(request.full_url, 403, SECRET, {}, io.BytesIO(SECRET.encode()))
            data = json.loads(request.data)
            self.case.assertEqual(data.pop("type"), "file")
            self.case.assertEqual(data.pop("format"), "base64")
            block = base64.b64decode(data.pop("content"), validate=True)
            self.case.assertEqual(len(block), 1024 * 1024)
            current = self.uploads.get(name, b"")
            if name == probe.CHUNKED_FILE:
                self.case.assertEqual(data, {"chunk": {0: 1, 1: 2, 2: -1}[len(current) // probe.MIB]})
            else:
                self.case.assertEqual(name, probe.SMALL_FILE)
                self.case.assertEqual(data, {})
                self.case.assertFalse(current)
            self.uploads[name] = current + block
            return FakeProxyResponse(status=201)
        self.case.fail("Unexpected proxy request")

    def get_proxy(self, request, endpoint, headers):
        if endpoint == "/api/contents?content=1":
            listing = [{"name": name} for name in [*self.uploads, SECRET]]
            return FakeProxyResponse(json.dumps(dict(path="", content=listing)).encode(), status=200)
        if endpoint.endswith("?content=0"):
            name = endpoint.split("/")[-1].split("?")[0]
            if name in self.uploads:
                model = dict(path=("/" + name if name == probe.SMALL_FILE else "/" + SECRET),
                             size=len(self.uploads[name]), content=SECRET)
                return FakeProxyResponse(json.dumps(model).encode(), status=200)
            raise HTTPError(request.full_url, 404, SECRET, {}, io.BytesIO())
        routes = {
            "/files/" + probe.DOWNLOAD_FILE: "files",
            "/files/content/" + probe.DOWNLOAD_FILE: "files_content",
            "/api/contents/" + probe.DOWNLOAD_FILE + "?type=file&format=base64&content=1": "contents_api",
        }
        route = routes[endpoint]
        status = 302 if route == "files" and self.extended_failure == "redirect" else 404
        if status == 302 or route not in self.working_routes:
            raise HTTPError(request.full_url, status, SECRET, {"Location": "https://invalid.example"},
                            io.BytesIO(SECRET.encode()))
        if route == "contents_api":
            self.case.assertNotIn("range", headers)
            model = dict(content=base64.b64encode(self.download_data).decode())
            return FakeProxyResponse(json.dumps(model).encode(), status=200)
        self.case.assertEqual(headers["accept-encoding"], "identity")
        start, end = (int(part) for part in headers["range"].removeprefix("bytes=").split("-"))
        self.case.assertEqual(end - start + 1, min(8 * probe.MIB, len(self.download_data)))
        if self.extended_failure == "redirect":
            raise HTTPError(request.full_url, 302, SECRET, {"Location": "https://invalid.example"},
                            io.BytesIO(SECRET.encode()))
        if self.full_download:
            return FakeProxyResponse(self.download_data, status=200)
        data = self.download_data[start:end + 1]
        if self.extended_failure == "download_hash":
            data = bytes([255]) + data[1:]
        return FakeProxyResponse(data, status=206, headers={
            "Content-Range": f"bytes {start}-{end}/{len(self.download_data)}" if self.extended_failure != "bad_range" else SECRET,
        })


class FakeProxyResponse(io.BytesIO):
    def __init__(self, data=b"", *, status, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


class FakeCallbackServer:
    server_port = 12345

    def __init__(self, address, handler):
        if address != ("127.0.0.1", 0):
            raise AssertionError(address)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def handle_request(self):
        pass


class ProbeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.client = self.folder / "client.json"
        self.client.write_text(json.dumps({"installed": CLIENT}))
        self.client.chmod(0o600)
        self.output = io.StringIO()
        self.errors = io.StringIO()
        self.status = None
        self.upstream = FakeUpstream(self)

    def run_probe(self, *, pasted=True, query_overrides=None, save_path=None,
                  refresh_path=None, dry_run=False, extended=False, extended_only=(),
                  list_only=False, accelerator=None, runtime_id=False, diagnose_create=False):
        params = {}

        @contextmanager
        def paste_reader(callbacks):
            auth_url = self.errors.getvalue().splitlines()[-1]
            self.assertTrue(auth_url.startswith(probe.AUTH_URL + "?"))
            params.update(parse_qs(urlsplit(auth_url).query))
            self.assertEqual(params["redirect_uri"], [REDIRECT])
            self.assertEqual(params["scope"], [probe.SCOPE])
            self.assertEqual(params["access_type"], ["offline"])
            self.assertEqual(params["prompt"], ["consent"])
            self.assertEqual(params["code_challenge_method"], ["S256"])
            query = urlencode({"code": CALLBACK_CODE, "state": params["state"][0],
                               **(query_overrides or {})})
            callbacks.put(((REDIRECT if pasted else "/") + "?" + query, pasted))
            yield

        argv = ["--client-file", str(self.client), "--quota-project", "test-project"]
        if save_path:
            argv.extend(["--save-refresh-token", str(save_path)])
        if refresh_path:
            argv.extend(["--refresh-token-file", str(refresh_path)])
        if dry_run:
            argv.append("--dry-run")
        if extended:
            argv.append("--extended")
        for stage in extended_only:
            argv.extend(["--extended-only", stage])
        if runtime_id:
            argv.append("--runtime-id")
        if diagnose_create:
            argv.append("--diagnose-create")
        if list_only:
            argv.append("--list-only")
        if accelerator is not None:
            argv.extend(["--spec-accelerator", accelerator])
        callback_server = FakeCallbackServer if refresh_path is None else DEFAULT
        with redirect_stdout(self.output), redirect_stderr(self.errors):
            with patch.object(probe, "build_opener", return_value=self.upstream), \
                    patch.object(probe, "CallbackServer", callback_server) as listener, \
                    patch.object(probe, "paste_reader", paste_reader):
                self.status = probe.main(argv)
                if refresh_path is not None:
                    listener.assert_not_called()
        if self.upstream.token_forms and refresh_path is None:
            verifier = self.upstream.token_forms[0]["code_verifier"]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            self.assertEqual(challenge.decode().rstrip("="), params["code_challenge"][0])
        self.assertNotIn(SECRET, self.output.getvalue() + self.errors.getvalue())
        self.assertNotIn("Traceback", self.errors.getvalue())
        self.assertNotIn("https://", self.output.getvalue())
        return {row["stage"]: row for row in map(json.loads, self.output.getvalue().splitlines())}

    def test_all_stages_pasted_oauth_and_redaction(self):
        rows = self.run_probe()
        self.assertEqual(self.status, 0)
        self.assertEqual(rows["summary"]["result"], "pass")
        self.assertNotIn("extended", rows["summary"])
        self.assertTrue(set(probe.FILE_STAGES + ("background", "drive_mount", "connection_token"))
                        .isdisjoint(rows))
        self.assertIsInstance(rows["summary"]["compute_estimate_seconds"], float)
        self.assertEqual(rows["get_runtime"]["host_pattern"], "*.prod.colab.dev")
        self.assertEqual(rows["create_runtime"]["spec_label"], "VARIANT_GPU/T4/SHAPE_STANDARD")
        self.assertTrue(rows["create_runtime"]["listed"])
        self.assertNotIn("shape", rows["create_runtime"])
        self.assertNotIn("shape", rows["get_runtime"])
        self.assertEqual(rows["get_subscription"]["tier"], "SUBSCRIPTION_TIER_PRO")
        self.assertEqual(rows["list_runtime_specs"]["eligible_specs"],
                         ["VARIANT_GPU/T4/SHAPE_STANDARD", "VARIANT_GPU/other/SHAPE_STANDARD"])
        self.assertEqual(rows["tools_list"]["tool_arguments"]["create_runtime"],
                         ["requestId", "runtime", "runtimeId"])
        self.assertEqual(rows["list_runtime_specs"]["total_spec_count"], 3)
        self.assertEqual(rows["list_runtime_specs"]["eligible_spec_count"], 2)
        self.assertEqual(rows["tools_list"]["tool_schemas"], self.upstream.schemas)
        self.assertEqual({stage for stage, row in rows.items() if "shape" in row},
                         {"get_subscription", "list_runtime_specs"})
        self.assertTrue(rows["refresh_1"]["refresh_token_changed"])
        self.assertFalse(rows["refresh_2"]["refresh_token_returned"])
        self.assertIsNone(rows["refresh_2"]["refresh_token_changed"])
        self.assertEqual(self.upstream.calls[:3], [
            ("initialize", {}), ("notifications/initialized", {}), ("tools/list", {}),
        ])
        self.assertEqual(self.upstream.calls[-2:], [
            ("delete_runtime", {"name": RUNTIME}), ("list_runtimes", {}),
        ])

    def run_extended(self, *, upstream=None, selected=()):
        self.upstream = upstream if upstream is not None else FakeExtendedUpstream(self)
        self.output.seek(0)
        self.output.truncate()
        refresh = self.folder / "extended-refresh"
        if not refresh.exists():
            probe.save_refresh_token(refresh, REFRESH)
        monotonic = probe.monotonic
        upstream = self.upstream
        wall_start = datetime(2099, 12, 31, 23, 54, tzinfo=timezone.utc)

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return (wall_start + timedelta(seconds=upstream.elapsed)).astimezone(tz)

        def clock():
            if selected == ("token",):
                return upstream.elapsed
            return monotonic() + upstream.elapsed

        def advance(seconds):
            self.upstream.elapsed += seconds

        with patch.object(probe, "sleep", side_effect=advance), \
                patch.object(probe, "monotonic", side_effect=clock), \
                patch.object(probe, "datetime", FakeDatetime):
            rows = self.run_probe(refresh_path=refresh, extended=True, extended_only=selected)
        self.assertEqual(self.errors.getvalue(), "")
        for value in [self.upstream.url, self.upstream.expiry, self.upstream.download_hash,
                      *filter(None, self.upstream.upload_hashes), *self.upstream.execution_ids]:
            self.assertNotIn(value, self.output.getvalue())
        self.assertEqual(list(rows)[-7:], [
            "delete_session", "verify_session_deleted", "delete_runtime", "verify_runtime_deleted",
            "refresh_1", "refresh_2", "summary",
        ])
        self.assertIsNone(self.upstream.runtime)
        self.assertIsNone(self.upstream.session)
        self.assertEqual(rows["summary"]["lifecycle"], "pass")
        return rows

    def test_extended_success_and_redaction(self):
        rows = self.run_extended()
        self.assertEqual(self.status, 0)
        self.assertEqual(list(rows)[list(rows).index("list_sessions") + 1:list(rows).index("delete_session")],
                         ["token", "background", "drive_mount", *probe.FILE_STAGES, "connection_token"])
        self.assertTrue(rows["background"]["started"])
        background = rows["background"]
        self.assertEqual(background["lines_seen"], 10)
        self.assertEqual(background["cleanup"], "pass")
        self.assertEqual(len(background["polls"]), 2)
        first, last = background["polls"]
        self.assertEqual({key: value for key, value in first.items() if key not in {"t", "exec_seconds"}}, {
            "lines": 4, "last_elapsed": 2.001, "alive": True, "state": "S", "cpu_ticks": 2,
            "loadavg": 0.42, "cpu_count": 2, "err_bytes": 18,
        })
        self.assertGreaterEqual(first["exec_seconds"], 0)
        self.assertGreaterEqual(last["t"] - first["t"], 1.9)
        self.assertFalse(last["alive"])
        for value in (probe.BACKGROUND_LOG, probe.BACKGROUND_PID, probe.BACKGROUND_ERR, "987654321"):
            self.assertNotIn(value, self.output.getvalue())
        self.assertTrue(rows["drive_mount"]["mounted"])
        scripts = [args["code"] for stage, args in self.upstream.calls if stage == "execute_code"]
        self.assertIn(probe.DRIVE_UNMOUNT, scripts)
        for script in scripts:
            compile(script, "<runtime probe>", "exec")
        self.assertTrue(rows["verify_uploads"]["small_match"])
        self.assertTrue(rows["verify_uploads"]["chunked_match"])
        self.assertGreater(rows["connection_token"]["seconds"], 0)
        for stage, size in (("upload_small", 1), ("upload_chunked", 3), ("download_range", 64)):
            self.assertEqual(rows[stage]["bytes"], size * probe.MIB)
            self.assertGreater(rows[stage]["mib_per_second"], 0)
        self.assertTrue(rows["download_range"]["range_supported"])
        self.assertEqual([call[2] for call in self.upstream.http_calls if call[1] == "/files/" + probe.DOWNLOAD_FILE],
                         [f"bytes={offset}-{offset + 8 * probe.MIB - 1}"
                          for offset in range(0, 64 * probe.MIB, 8 * probe.MIB)])
        self.assertEqual(rows["summary"]["extended"], {
            "background": "pass", "drive_mount": "pass", "files": dict.fromkeys(probe.FILE_STAGES, "pass"),
        })

    def test_runtime_id_replay_and_collision(self):
        for honored, replay, collision in (
            (True, "same", "ALREADY_EXISTS"),
            (False, "ALREADY_EXISTS", "same"),
            (True, "different", "different"),
        ):
            with self.subTest(honored=honored, replay=replay, collision=collision):
                self.setUp()
                rows, output = self.exercise_runtime_id(honored, replay, collision)
                self.assertEqual(self.status, 0)
                self.assertTrue(rows["create_runtime"]["runtime_id_requested"])
                self.assertIs(rows["create_runtime"]["runtime_id_honored"], honored)
                self.assertTrue(rows["create_runtime"]["listed"])
                for stage, outcome in (("create_replay", replay), ("create_collision", collision)):
                    if outcome == "ALREADY_EXISTS":
                        self.assertEqual(rows[stage], {
                            "stage": stage, "result": "fail", "error_type": "ALREADY_EXISTS",
                        })
                    else:
                        self.assertEqual(rows[stage], {
                            "stage": stage, "result": "pass", "same_runtime": outcome == "same",
                        })
                count = 1 + (replay == "different") + (collision == "different")
                self.assertEqual(sum(row["stage"] == "verify_runtime_deleted" and row["result"] == "pass"
                                     for row in output), count)

    def test_runtime_id_fallback(self):
        for reject in ("tool", "operation"):
            with self.subTest(reject=reject):
                self.setUp()
                rows, output = self.exercise_runtime_id(False, "same", "same", reject=reject)
                create = [row for row in output if row["stage"] == "create_runtime"]
                self.assertEqual(self.status, 0)
                self.assertEqual([row["result"] for row in create], ["fail", "pass"])
                self.assertEqual(create[0]["error_type"], "INVALID_ARGUMENT")
                self.assertTrue(create[1]["runtime_id_requested"])
                self.assertFalse(create[1]["runtime_id_honored"])
                self.assertTrue(create[1]["runtime_id_fallback"])
                self.assertNotIn("create_replay", rows)
                self.assertNotIn("create_collision", rows)

    def test_runtime_id_deadline_with_orphan(self):
        _, output = self.exercise_runtime_id(False, "same", "same", orphan="present")
        failure = next(row for row in output if row["stage"] == "create_runtime"
                       and row["result"] == "fail")
        self.assertEqual(failure["error_type"], "DEADLINE_EXCEEDED")
        self.assertIs(failure["orphan_found"], True)
        self.assertEqual(self.status, 0)

    def test_runtime_id_deadline_without_orphan(self):
        rows, output = self.exercise_runtime_id(False, "same", "same", orphan="absent")
        failure = next(row for row in output if row["stage"] == "create_runtime"
                       and row["result"] == "fail")
        self.assertIs(failure["orphan_found"], False)
        self.assertTrue(rows["create_runtime"]["runtime_id_fallback"])
        self.assertEqual(self.status, 0)

    def test_runtime_id_deadline_with_failed_orphan_check(self):
        rows, _ = self.exercise_runtime_id(False, "same", "same", orphan="unreadable")
        self.assertEqual(rows["create_runtime"]["error_type"], "DEADLINE_EXCEEDED")
        self.assertEqual(rows["create_runtime"]["orphan_check"], "fail")
        self.assertEqual(rows["create_runtime"]["orphan_check_error_type"], "UNAVAILABLE")
        self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")
        self.assertEqual(self.status, 1)

    def test_runtime_id_deadline_with_late_orphan(self):
        rows, output = self.exercise_runtime_id(False, "same", "same", orphan="late")
        failure = next(row for row in output if row["stage"] == "create_runtime"
                       and row["result"] == "fail")
        self.assertIs(failure["orphan_found"], False)
        self.assertTrue(rows["create_runtime"]["runtime_id_fallback"])
        self.assertEqual(self.status, 0)

    def test_runtime_id_cleanup_continues_after_failed_delete(self):
        rows, output = self.exercise_runtime_id(True, "different", "different", fail_delete=True)
        self.assertEqual(self.status, 1)
        self.assertEqual(rows["cleanup"]["cleanup"], "unverified")
        self.assertEqual([row["result"] for row in output if row["stage"] == "verify_runtime_deleted"],
                         ["fail", "pass", "pass"])

    def test_runtime_id_requires_extended(self):
        rows = self.run_probe(runtime_id=True)
        self.assertEqual(self.status, 2)
        self.assertEqual(rows["arguments"]["error_type"], "arguments_invalid")
        self.assertEqual(self.upstream.calls, [])

    def exercise_runtime_id(self, honored, replay, collision, *, reject=False, fail_delete=False, orphan=None):
        upstream = self.upstream = FakeExtendedUpstream(self)
        active = {}
        page_token = SECRET + "_page"
        list_failed = False
        upstream.schemas["list_runtimes"]["properties"]["pageToken"] = {"type": "string"}
        original = upstream.create_runtime
        primary = RUNTIME
        runtime_id = "portico-probe-0123456789abcdef"
        expected_name = "runtimes/" + runtime_id

        def create(args):
            nonlocal primary
            calls = [arguments for tool, arguments in upstream.calls if tool == "create_runtime"]
            if orphan and "runtimeId" in args:
                if orphan == "present":
                    active[expected_name] = None
                return {"done": True, "error": {"code": 4, "message": runtime_id}}
            if reject == "operation" and len(calls) == 1:
                return {"operation": {"done": True, "error": {"code": 3, "message": runtime_id}}}
            if len(calls) == 1 or reject or orphan:
                result = original(args)
                primary = expected_name if honored else RUNTIME
                active[primary] = None
                result["runtime"]["name"] = primary
                return result
            outcome = replay if len(calls) == 2 else collision
            if outcome == "ALREADY_EXISTS":
                if len(calls) == 3:
                    return {"operation": {"done": True, "error": {"code": 6, "message": runtime_id}}}
                return {"done": True, "error": {"code": 6, "message": runtime_id}}
            name = primary if outcome == "same" else f"{OTHER_RUNTIME}_{len(calls)}"
            active[name] = None
            return {"runtime": {"name": name}}

        def delete(args):
            name = args["name"]
            if fail_delete and name == primary:
                return {"error": {"status": "UNAVAILABLE", "message": name}}
            if args.get("allowMissing"):
                active.pop(name, None)
            else:
                del active[name]
            if orphan == "late" and name == primary:
                active[expected_name] = None
            return {}

        def list_runtimes(args):
            nonlocal list_failed
            if orphan == "unreadable" and not list_failed:
                list_failed = True
                return {"error": {"status": "UNAVAILABLE", "message": expected_name}}
            if orphan in {"present", "late"} and not args:
                return {"runtimes": [{"name": name} for name in active if name != expected_name],
                        "nextPageToken": page_token}
            if args:
                self.assertEqual(args, {"pageToken": page_token})
                return {"runtimes": [{"name": expected_name}] if expected_name in active else []}
            return {"runtimes": [{"name": name} for name in active]}

        def get_runtime(args):
            self.assertEqual(args, {"name": primary})
            return {"name": primary, "connectionInfo": {
                "url": upstream.url, "token": SECRET, "expireTime": upstream.expiry,
            }}

        if reject == "tool":
            def create_result(args):
                if "runtimeId" in args:
                    return {"isError": True, "content": [
                        {"type": "text", "text": "INVALID_ARGUMENT " + runtime_id},
                    ]}
                return {"structuredContent": create(args)}

            upstream.tool_results["create_runtime"] = create_result
        else:
            upstream.create_runtime = create
        upstream.delete_runtime = delete
        upstream.get_runtime = get_runtime
        upstream.create_session = lambda args: {"name": primary + "/sessions/probe-session"}
        upstream.list_sessions = lambda args: {"sessions": [{"name": primary + "/sessions/probe-session"}]}
        upstream.delete_session = lambda args: setattr(upstream, "list_sessions", lambda args: {}) or {}
        upstream.list_runtimes = list_runtimes
        with patch.object(probe.secrets, "token_hex", return_value=runtime_id.removeprefix("portico-probe-")) as generate:
            # Skip the token wait in these ID-focused tests.
            upstream.execute_code = lambda args: {
                "stdout": "42" if args["code"] == "print(6*7)" else upstream.mount_output,
            }
            rows = self.run_probe(extended=True, extended_only=("drive",), runtime_id=True)
        generate.assert_called_once_with(8)
        calls = [args for tool, args in upstream.calls if tool == "create_runtime"]
        self.assertEqual(calls[0]["runtimeId"], runtime_id)
        first_id = UUID(calls[0]["requestId"])
        self.assertEqual(first_id.version, 4)
        if orphan:
            id_attempts = calls[:probe.CREATE_ATTEMPTS]
            self.assertEqual(id_attempts, [calls[0]] * probe.CREATE_ATTEMPTS)
            fallback_calls = calls[probe.CREATE_ATTEMPTS:]
            if orphan == "unreadable":
                self.assertEqual(fallback_calls, [])
            else:
                self.assertEqual(len(fallback_calls), 1)
                self.assertNotIn("runtimeId", fallback_calls[0])
                self.assertNotEqual(fallback_calls[0]["requestId"], calls[0]["requestId"])
            orphan_deletes = [args for tool, args in upstream.calls
                              if tool == "delete_runtime" and args["name"] == expected_name]
            self.assertEqual(orphan_deletes, [] if orphan == "absent" else [
                {"name": expected_name, "allowMissing": True},
            ])
            self.assertEqual(upstream.calls[-1], (
                "list_runtimes", {"pageToken": page_token} if orphan in {"present", "late"} else {},
            ))
        elif reject:
            self.assertEqual(len(calls), 2)
            self.assertNotIn("runtimeId", calls[1])
            self.assertNotEqual(calls[1]["requestId"], calls[0]["requestId"])
        else:
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[0], calls[1])
            self.assertNotEqual(calls[2]["requestId"], calls[0]["requestId"])
            self.assertEqual(dict(calls[2], requestId=calls[0]["requestId"]), calls[0])
        self.assertEqual(list(active), [primary] if fail_delete else [])
        for value in (runtime_id, RUNTIME, page_token, upstream.url, upstream.expiry,
                      *[args["requestId"] for args in calls]):
            self.assertNotIn(value, self.output.getvalue() + self.errors.getvalue())
        return rows, list(map(json.loads, self.output.getvalue().splitlines()))

    def test_token_samples_without_change(self):
        rows = self.run_extended(selected=("token",))
        self.assertEqual(self.status, 0)
        self.assertEqual(rows["summary"]["token_refresh"], "unchanged")
        self.assertEqual([sample["t"] for sample in rows["token"]["samples"]], [150, 300])
        for sample in rows["token"]["samples"]:
            self.assertFalse(sample["token_changed"])
            self.assertFalse(sample["url_changed"])
            self.assertEqual(sample["expire_shift_seconds"], 0)
            self.assertIs(type(sample["seconds_to_expiry"]), int)
        self.assertEqual([sample["seconds_to_expiry"] for sample in rows["token"]["samples"]], [209, 59])
        self.assertEqual(self.upstream.http_calls, [])

    def test_token_change_checks_old_and_new_status_once(self):
        upstream = FakeExtendedUpstream(self)
        get_runtime = upstream.get_runtime
        open_request = upstream.open
        proxy_calls = []
        new_url = upstream.url + "/refreshed"
        new_expiry = "2100-01-01T00:00:59.123456789Z"

        def refreshed(args):
            result = get_runtime(args)
            if upstream.elapsed >= 150:
                result["connectionInfo"].update(token=ROTATED, url=new_url, expireTime=new_expiry)
            return result

        def request(req, timeout):
            if req.full_url in {probe.MCP_URL, probe.TOKEN_URL}:
                return open_request(req, timeout)
            self.assertEqual(req.get_method(), "GET")
            token = dict(req.header_items())["X-colab-runtime-proxy-token"]
            proxy_calls.append((req.full_url, token))
            if token == SECRET:
                raise HTTPError(req.full_url, 401, SECRET, {}, io.BytesIO(SECRET.encode()))
            return FakeProxyResponse(SECRET.encode(), status=200)

        upstream.get_runtime = refreshed
        upstream.open = request
        rows = self.run_extended(upstream=upstream, selected=("token",))
        self.assertEqual(self.status, 0)
        self.assertEqual(rows["summary"]["token_refresh"], "changed")
        self.assertEqual(rows["token"]["old_token_status"], 401)
        self.assertEqual(rows["token"]["new_token_status"], 200)
        self.assertEqual(proxy_calls, [
            (upstream.url + "/api/contents?content=0", SECRET),
            (new_url + "/api/contents?content=0", ROTATED),
        ])
        for sample in rows["token"]["samples"]:
            self.assertTrue(sample["token_changed"])
            self.assertTrue(sample["url_changed"])
            self.assertEqual(sample["expire_shift_seconds"], 60)
        for value in (new_url, new_expiry, ROTATED):
            self.assertNotIn(value, self.output.getvalue())

    def test_token_samples_with_unreadable_expiry(self):
        upstream = FakeExtendedUpstream(self)
        upstream.expiry = "private-invalid-timestamp"
        rows = self.run_extended(upstream=upstream, selected=("token",))
        self.assertEqual(self.status, 0)
        self.assertEqual(rows["token"]["result"], "pass")
        self.assertEqual(rows["summary"]["token_refresh"], "unchanged")
        for sample in rows["token"]["samples"]:
            self.assertIsNone(sample["expire_shift_seconds"])
            self.assertIsNone(sample["seconds_to_expiry"])

    def test_token_wait_interruption_cleans_up(self):
        upstream = self.upstream = FakeExtendedUpstream(self)

        def interrupt(seconds):
            upstream.elapsed += seconds
            os.kill(os.getpid(), signal.SIGINT)

        with patch.object(probe, "sleep", side_effect=interrupt) as sleep:
            rows = self.run_probe(extended=True, extended_only=("token",))
        sleep.assert_called_once_with(1)
        self.assertEqual(self.status, 1)
        self.assertEqual(rows["token"]["error_type"], "interrupted")
        self.assertEqual(rows["token"]["samples"], [])
        self.assertEqual(rows["summary"]["token_refresh"], "error")
        self.assertEqual(rows["verify_session_deleted"]["result"], "pass")
        self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")
        self.assertEqual(sum(tool == "get_runtime" for tool, _ in upstream.calls), 1)

    def test_extended_full_download_fallback(self):
        upstream = FakeExtendedUpstream(self)
        upstream.full_download = True
        rows = self.run_extended(upstream=upstream)
        self.assertEqual(self.status, 0)
        self.assertFalse(rows["download_range"]["range_supported"])
        self.assertEqual(rows["download_range"]["bytes"], 64 * probe.MIB)
        self.assertEqual(sum(call[1] == "/files/" + probe.DOWNLOAD_FILE for call in upstream.http_calls), 1)

    def test_extended_rejects_unexpected_proxy_before_http(self):
        for url in [
            "http://aa.bb.prod.r.colab.dev", "https://aa.prod.r.colab.dev",
            "https://aa.bb.cc.prod.r.colab.dev", "https://aa.bb.prod.r.colab.dev.example.com",
            "https://aa.bb.prod.r.colab.dev@invalid.example",
            "https://fixture@aa.bb.prod.r.colab.dev", "https://aa.bb.prod.r.colab.dev:bad",
        ]:
            with self.subTest(url=url):
                upstream = FakeExtendedUpstream(self)
                upstream.url = url
                rows = self.run_extended(upstream=upstream)
                self.assertEqual(self.status, 1)
                self.assertEqual(upstream.http_calls, [])
                for stage in ("get_runtime", "upload_small", "upload_chunked", "download_range"):
                    self.assertEqual(rows[stage]["error_type"], "host_unexpected")

    def test_extended_drive_json_filters_fields_and_errors(self):
        for output, expected in [
            ("authorization URL: " + SECRET, "response_invalid"),
            (json.dumps({"mounted": "false", "error_type": "RuntimeError"}), "response_invalid"),
            (json.dumps({"mounted": False, "error_type": "RuntimeError", SECRET: SECRET}), "RuntimeError"),
            (json.dumps({"mounted": False, "error_type": "https://" + SECRET}), "mount_failed"),
        ]:
            with self.subTest(expected=expected):
                upstream = FakeExtendedUpstream(self)
                upstream.mount_output = output
                rows = self.run_extended(upstream=upstream)
                self.assertEqual(self.status, 1)
                self.assertFalse(rows["drive_mount"]["mounted"])
                self.assertEqual(rows["drive_mount"]["error_type"], expected)
                self.assertNotIn(probe.DRIVE_UNMOUNT, [args.get("code") for _, args in upstream.calls])

    def test_extended_stage_failures_still_verify_cleanup(self):
        for failure, stage, error in [
            ("background", "background", "execution_failed"),
            ("poll", "background", "execution_failed"),
            ("drive_mount", "drive_mount", "DEADLINE_EXCEEDED"),
            ("unmount", "drive_mount", "execution_failed"),
            ("upload_small", "upload_small", "http_403"),
            ("upload_chunked", "upload_chunked", "http_403"),
            ("verify_uploads", "verify_uploads", "execution_failed"),
            ("download_range", "download_range", "execution_failed"),
            ("redirect", "download_range", "http_302"),
            ("download_hash", "download_range", "hash_mismatch"),
        ]:
            with self.subTest(failure=failure):
                upstream = FakeExtendedUpstream(self)
                upstream.extended_failure = failure
                rows = self.run_extended(upstream=upstream)
                self.assertEqual(self.status, 1)
                self.assertEqual(rows[stage]["error_type"], error)
                self.assertEqual(rows["connection_token"]["result"], "pass")
                if failure == "upload_small":
                    self.assertFalse(rows["verify_uploads"]["small_match"])
                    self.assertTrue(rows["verify_uploads"]["chunked_match"])

    def test_extended_located_uploads_recover_and_use_proxy_root(self):
        for directory in ("/", "/root"):
            with self.subTest(directory=directory):
                upstream = FakeExtendedUpstream(self)
                upstream.upload_directory = directory
                rows = self.run_extended(upstream=upstream)
                self.assertEqual(self.status, 0)
                self.assertEqual(rows["verify_uploads"]["error_type"], "hash_mismatch")
                self.assertEqual(rows["verify_uploads_located"]["result"], "pass")
                self.assertEqual(upstream.download_directory, directory)
                location = rows["locate_uploads"]
                self.assertEqual(location["home"], "other")
                self.assertEqual(location["env_names"], ["JPY_PARENT_PID"])
                self.assertEqual(location["uploads"][probe.SMALL_FILE],
                                 [dict(directory=directory, size=probe.MIB, match=True)])
                self.assertEqual(location["proxy"]["root"],
                                 dict(http_status=200, path="other", size=None, count=3,
                                      small_present=True, chunked_present=True))
                self.assertEqual(location["proxy"][probe.SMALL_FILE]["path"], "/" + probe.SMALL_FILE)
                self.assertEqual(location["proxy"][probe.CHUNKED_FILE]["path"], "other")

    def test_extended_upload_search_without_usable_location(self):
        for directory, truncated in ((None, False), (None, True), ("/bad path/" + SECRET, False)):
            with self.subTest(directory=directory, truncated=truncated):
                upstream = FakeExtendedUpstream(self)
                upstream.upload_directory = directory
                upstream.search_truncated = truncated
                rows = self.run_extended(upstream=upstream)
                self.assertEqual(self.status, 1)
                location = rows["locate_uploads"]
                self.assertIs(location["search_truncated"], truncated)
                self.assertEqual(location["uploads"][probe.SMALL_FILE],
                                 [dict(directory="other", size=probe.MIB, match=True)] if directory else [])
                self.assertEqual(rows["verify_uploads_located"]["error_type"], "hash_mismatch")
                self.assertEqual(upstream.download_directory, "/content")

    def test_extended_download_route_order_and_failover(self):
        for routes, failure, working in [
            ({"files_content"}, None, "files_content"),
            ({"contents_api"}, None, "contents_api"),
            ({"files", "files_content", "contents_api"}, None, "files"),
            ({"files", "contents_api"}, "bad_range", "contents_api"),
            (set(), None, None),
        ]:
            with self.subTest(routes=routes, failure=failure):
                upstream = FakeExtendedUpstream(self)
                upstream.download_data = bytes(probe.MIB)
                upstream.download_hash = hashlib.sha256(upstream.download_data).hexdigest()
                upstream.working_routes = routes
                upstream.extended_failure = failure
                with patch.object(probe, "DOWNLOAD_BYTES", probe.MIB):
                    rows = self.run_extended(upstream=upstream)
                download = rows["download_range"]
                self.assertEqual(self.status, int(working is None))
                self.assertEqual(download["working_route"], working)
                self.assertEqual(list(download["routes"]), ["files", "files_content", "contents_api"])
                for route, attempt in download["routes"].items():
                    self.assertIs(attempt["match"], route in routes and not (failure and route == "files"))
                    self.assertEqual(attempt["http_status"], (200 if route == "contents_api" else 206)
                                     if route in routes else 404)
                    self.assertIs(attempt["range_supported"],
                                  route in routes and route != "contents_api" and not failure)

    def test_extended_drive_wait_frames_and_auth_flag(self):
        upstream = FakeExtendedUpstream(self)
        upstream.mount_output = json.dumps(dict(
            mounted=False, error_type="TimeoutError", auth_prompt_seen=True,
            waiting_frames=[["wrapper", "mount"]] * 8 + [[SECRET, "bad name"],
                                                         ["_message", "blocking_request"]]))
        rows = self.run_extended(upstream=upstream)
        drive = rows["drive_mount"]
        self.assertEqual(drive["error_type"], "TimeoutError")
        self.assertTrue(drive["auth_prompt_seen"])
        self.assertEqual(len(drive["waiting_frames"]), 8)
        self.assertEqual(drive["waiting_frames"][-2:], [["other", "other"], ["_message", "blocking_request"]])

    def test_kernel_search_walk_prunes_directories_and_hashes_found_files(self):
        uploads = self.folder / "uploads"
        uploads.mkdir()
        (uploads / probe.SMALL_FILE).write_bytes(b"test")
        expected = {probe.SMALL_FILE: hashlib.sha256(b"test").hexdigest(), probe.CHUNKED_FILE: None}

        def walk(root):
            self.assertEqual(root, "/")
            directories = ["proc", "sys", "dev", "usr", "lib64", "content", "data"]
            yield "/", directories, []
            self.assertEqual(directories, ["content", "data"])
            directories = ["drive", "other"]
            yield "/content", directories, []
            self.assertEqual(directories, ["other"])
            yield str(uploads), [], [probe.SMALL_FILE]
            yield "/data", [], ["irrelevant"] * 200000

        output = io.StringIO()
        with patch.object(os, "walk", walk), redirect_stdout(output):
            exec(probe.LOCATE_UPLOADS, {"expected": expected})
        result = json.loads(output.getvalue())
        self.assertTrue(result["search_truncated"])
        self.assertEqual(result["uploads"][probe.SMALL_FILE],
                         [dict(directory=str(uploads), size=4, match=True)])
        self.assertEqual(result["uploads"][probe.CHUNKED_FILE], [])

    def test_kernel_drive_alarm_captures_waiting_frame_and_discards_prompt(self):
        def blocking_request(_path):
            print("ignored accounts.google", end="")
            print(".com/" + SECRET)
            signal.raise_signal(signal.SIGALRM)

        colab = SimpleNamespace(drive=SimpleNamespace(mount=blocking_request))
        output = io.StringIO()
        with patch.dict("sys.modules", {"google": SimpleNamespace(colab=colab), "google.colab": colab}):
            with redirect_stdout(output):
                exec(probe.DRIVE_MOUNT, {})
        result = json.loads(output.getvalue())
        self.assertNotIn(SECRET, output.getvalue())
        self.assertTrue(result["auth_prompt_seen"])
        self.assertEqual(result["error_type"], "TimeoutError")
        self.assertEqual(result["waiting_frames"][-1], ["test_probe_colab", "blocking_request"])

    def test_extended_invalid_expiry(self):
        upstream = FakeExtendedUpstream(self)
        upstream.expiry = "2099-12-31T23:59:59"
        rows = self.run_extended(upstream=upstream)
        self.assertEqual(self.status, 1)
        self.assertEqual(rows["connection_token"], {
            "stage": "connection_token", "result": "fail", "error_type": "expiry_invalid",
        })

    def test_background_reports_deadline_with_partial_progress(self):
        for alive, state in ((False, None), (True, "T")):
            with self.subTest(alive=alive, state=state):
                upstream = FakeExtendedUpstream(self)
                upstream.poll_samples = [dict(upstream.poll_samples[0], alive=alive, state=state)]
                rows = self.run_extended(upstream=upstream, selected=("background",))
                background = rows["background"]
                self.assertEqual(self.status, 1)
                self.assertEqual(background["error_type"], "DEADLINE_EXCEEDED")
                self.assertEqual(background["lines_seen"], 4)
                self.assertEqual(background["cleanup"], "pass")
                self.assertEqual(len(background["polls"]), 30)
                self.assertTrue(all(poll["alive"] is alive and poll["state"] == state
                                    for poll in background["polls"]))

    def test_background_slow_execute_records_fewer_polls(self):
        upstream = FakeExtendedUpstream(self)
        upstream.poll_delay = 31
        rows = self.run_extended(upstream=upstream, selected=("background",))
        background = rows["background"]
        self.assertEqual(self.status, 1)
        self.assertEqual(background["error_type"], "DEADLINE_EXCEEDED")
        self.assertEqual(len(background["polls"]), 2)
        self.assertAlmostEqual(background["polls"][0]["exec_seconds"], 31, delta=0.1)
        self.assertAlmostEqual(background["polls"][1]["t"], 64, delta=0.1)

    def test_background_cleanup_failure_preserves_pass(self):
        upstream = FakeExtendedUpstream(self)
        upstream.extended_failure = "cleanup"
        rows = self.run_extended(upstream=upstream, selected=("background",))
        self.assertEqual(self.status, 0)
        self.assertEqual(rows["background"]["result"], "pass")
        self.assertEqual(rows["background"]["cleanup"], "fail")

    def test_background_filters_untrusted_diagnostic_values(self):
        upstream = FakeExtendedUpstream(self)
        upstream.poll_samples = [
            dict(lines=10, last_elapsed=float("nan"), alive=SECRET, state=SECRET,
                 cpu_ticks=True, loadavg=float("inf"), cpu_count=SECRET, err_bytes=SECRET),
        ]
        rows = self.run_extended(upstream=upstream, selected=("background",))
        self.assertEqual(self.status, 0)
        poll, = rows["background"]["polls"]
        for field in ("last_elapsed", "alive", "state", "cpu_ticks", "loadavg", "cpu_count", "err_bytes"):
            self.assertIsNone(poll[field])

    def test_extended_only_selects_stages(self):
        for selected in (("background",), ("drive", "files")):
            with self.subTest(selected=selected):
                rows = self.run_extended(selected=selected)
                self.assertEqual(self.status, 0)
                for option, stages in (("background", ("background",)), ("drive", ("drive_mount",)),
                                       ("files", probe.FILE_STAGES)):
                    for stage in stages:
                        self.assertEqual(rows[stage]["result"], "pass" if option in selected else "skip")
                scripts = [args["code"] for stage, args in self.upstream.calls if stage == "execute_code"]
                self.assertEqual(probe.BACKGROUND_START in scripts, "background" in selected)
                self.assertEqual(probe.BACKGROUND_CLEANUP in scripts, "background" in selected)
                self.assertEqual(probe.DRIVE_MOUNT in scripts, "drive" in selected)
                self.assertEqual(bool(self.upstream.http_calls), "files" in selected)
                self.assertEqual(rows["refresh_2"]["result"], "pass")

    def test_extended_only_rejects_invalid_value_or_mode(self):
        for extended, value in ((True, SECRET), (False, "background")):
            with self.subTest(extended=extended):
                self.output.seek(0)
                self.output.truncate()
                rows = self.run_probe(extended=extended, extended_only=(value,))
                self.assertEqual(self.status, 2)
                self.assertEqual(rows["arguments"]["error_type"], "arguments_invalid")
                self.assertEqual(self.upstream.calls, [])

    def test_loopback_callback_form_and_token_save(self):
        path = self.folder / "refresh"
        rows = self.run_probe(pasted=False, save_path=path)
        self.assertEqual(rows["save_refresh_token"]["result"], "pass")
        self.assertEqual(path.read_text(), ROTATED + "\n")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_callback_handler_replies_with_fixed_html(self):
        class Connection:
            def settimeout(self, timeout):
                pass

            def makefile(self, mode, _buffering):
                return io.BytesIO(
                    f"GET /?code={CALLBACK_CODE} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
                )

            def sendall(self, data):
                wire.write(data)

        wire = io.BytesIO()
        callbacks = Queue()
        with redirect_stderr(self.errors):
            probe.CallbackHandler(Connection(), ("127.0.0.1", 12345),
                                  SimpleNamespace(callbacks=callbacks))
        self.assertIn(b"200 OK", wire.getvalue())
        self.assertIn(b"Return to the terminal", wire.getvalue())
        self.assertNotIn(SECRET.encode(), wire.getvalue())
        self.assertEqual(self.errors.getvalue(), "")
        self.assertEqual(callbacks.get_nowait(), ("/?code=" + CALLBACK_CODE, False))

    def test_state_mismatch(self):
        rows = self.run_probe(query_overrides={"state": SECRET})
        self.assertEqual(rows["oauth"]["error_type"], "state_mismatch")
        self.assertFalse(self.upstream.token_forms)

    def test_oauth_error(self):
        rows = self.run_probe(query_overrides={"error": SECRET})
        self.assertEqual(rows["oauth"]["error_type"], "oauth_denied")
        self.assertFalse(self.upstream.token_forms)

    def test_scope_missing(self):
        self.upstream.omit_scope = True
        rows = self.run_probe()
        self.assertEqual(rows["oauth"]["error_type"], "scope_missing")
        self.assertFalse(rows["oauth"]["scope_ok"])
        self.assertFalse(self.upstream.calls)

    def test_creation_retry_reuses_request_id(self):
        self.upstream.deadlines = 2
        rows = self.run_probe()
        calls = [args for tool, args in self.upstream.calls if tool == "create_runtime"]
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls, calls[:1] * 3)
        self.assertEqual(rows["summary"]["result"], "pass")

    def test_creation_retry_exhaustion_reports_unverified(self):
        self.upstream.deadlines = 4
        rows = self.run_probe()
        self.assertEqual(rows["create_runtime"]["error_type"], "DEADLINE_EXCEEDED")
        self.assertEqual(rows["cleanup"]["cleanup"], "unverified")
        self.assertEqual(sum(tool == "create_runtime" for tool, _ in self.upstream.calls), 3)
        self.assertNotIn("delete_runtime", rows)

    def test_no_eligible_spec(self):
        for response in (None, {}, {"runtimeSpecs": []}):
            with self.subTest(response=response):
                self.setUp()
                self.upstream.eligible = False
                if response is not None:
                    self.upstream.list_runtime_specs = lambda _args: response
                rows = self.run_probe()
                self.assertEqual(rows["create_runtime"]["error_type"], "no_eligible_spec")
                self.assertNotIn("create_runtime", dict(self.upstream.calls))
                self.assertEqual(rows["summary"]["refresh"], "pass")

    def test_specs_with_omitted_eligibility(self):
        self.upstream.list_runtime_specs = lambda _args: {"runtimeSpecs": [
            {"key": {**SPEC, "accelerator": "L4"}, "eligible": True},
            {"key": SPEC, "eligible": True},
            {"key": SPEC, "eligible": False},
            {"key": {"variant": "VARIANT_CPU"}},
            {"key": SPEC, "reason": SECRET + "_reason"},
            {},
            *[{"key": SPEC} for _ in range(5)],
        ]}
        rows = self.run_probe()
        self.assertEqual(self.status, 0)
        specs = rows["list_runtime_specs"]
        self.assertEqual(specs["total_spec_count"], 11)
        self.assertEqual(specs["eligible_spec_count"], 2)
        self.assertEqual(specs["eligible_specs"],
                         ["VARIANT_GPU/L4/SHAPE_STANDARD", "VARIANT_GPU/T4/SHAPE_STANDARD"])
        for payload in (specs["shape"]["structuredContent"],
                        specs["shape"]["content"]["items"][0]["text"]):
            shape = payload["runtimeSpecs"]
            self.assertEqual(shape["length"], 11)
            self.assertEqual(len(shape["items"]), 3)
            self.assertEqual(shape["keys_union"], ["eligible", "key", "reason"])
            self.assertEqual(shape["key_sets"], 4)

    def test_invalid_runtime_specs(self):
        entries = [{"key": SPEC, "eligible": value} for value in ("true", 1, None)]
        entries.append({"eligible": True})
        entries.extend({"eligible": True, "key": {k: v for k, v in SPEC.items() if k != field}}
                       for field in SPEC)
        for entry in entries:
            with self.subTest(entry=entry):
                self.setUp()
                self.upstream.list_runtime_specs = lambda _args: {"runtimeSpecs": [entry]}
                rows = self.run_probe()
                self.assertEqual(rows["list_runtime_specs"]["error_type"], "response_invalid")
                self.assertNotIn("create_runtime", dict(self.upstream.calls))

    def test_schema_mismatch_prevents_creation(self):
        self.upstream.schemas["delete_runtime"]["properties"] = {"differentName": {}}
        rows = self.run_probe()
        self.assertEqual(rows["schema_check"]["error_type"], "schema_mismatch")
        self.assertNotIn("create_runtime", dict(self.upstream.calls))

    def test_failures_before_create_do_not_delete(self):
        for stage in ("get_subscription", "list_runtime_specs"):
            with self.subTest(stage=stage):
                self.setUp()
                self.upstream.fail_at = stage
                rows = self.run_probe()
                self.assertEqual(rows[stage]["result"], "fail")
                self.assertEqual(rows[stage]["shape"], {
                    "isError": "bool", "content": {
                        "length": 1, "items": [{"type": "str", "text": "str"}],
                        "keys_union": ["text", "type"], "key_sets": 1,
                    },
                })
                self.assertNotIn("delete_runtime", dict(self.upstream.calls))

    def test_failures_after_create_still_delete_runtime(self):
        for stage in ("get_runtime", "create_session", "execute_code", "list_sessions",
                      "delete_session"):
            with self.subTest(stage=stage):
                self.setUp()
                self.upstream.fail_at = stage
                rows = self.run_probe()
                self.assertEqual(rows[stage]["result"], "fail")
                self.assertIn("shape", rows[stage])
                self.assertEqual(rows[stage]["error_hints"], [])
                self.assertEqual(rows["delete_runtime"]["result"], "pass")
                self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")
                self.assertIsNone(self.upstream.runtime)
                if stage in ("execute_code", "list_sessions"):
                    self.assertEqual(rows["verify_session_deleted"]["result"], "pass")

    def test_runtime_spec_schema_rejects_invalid_references_and_required_fields(self):
        for invalid in ("missing", "cycle", "required"):
            with self.subTest(invalid=invalid):
                self.setUp()
                definitions = self.upstream.schemas["create_runtime"]["$defs"]
                if invalid == "missing":
                    del definitions["Key"]
                elif invalid == "cycle":
                    definitions["Key"] = {"$ref": "#/$defs/Key"}
                else:
                    definitions["Key"]["required"].remove("accelerator")
                rows = self.run_probe()
                self.assertEqual(rows["schema_check"]["error_type"], "schema_mismatch")
                self.assertNotIn("create_runtime", dict(self.upstream.calls))

    def test_none_accelerator_selects_standard_cpu_spec(self):
        cpu_spec = {"variant": "VARIANT_CPU", "accelerator": "NONE", "shape": "SHAPE_STANDARD"}
        self.upstream.expected_spec = cpu_spec
        self.upstream.list_runtime_specs = lambda _args: {"runtimeSpecs": [
            {"key": SPEC, "eligible": True},
            {"key": {**cpu_spec, "variant": "VARIANT_GPU"}, "eligible": True},
            {"key": {**cpu_spec, "shape": "SHAPE_HIGHMEM"}, "eligible": True},
            {"key": cpu_spec, "eligible": True},
        ]}
        rows = self.run_probe(accelerator="NONE")
        self.assertEqual(self.status, 0)
        self.assertEqual(rows["create_runtime"]["spec_label"], "VARIANT_CPU/NONE/SHAPE_STANDARD")

    def test_create_runtime_failure_omits_shape(self):
        self.upstream.create_runtime = lambda _args: {
            "connectionInfo": {"token": SECRET, "url": "https://private.example.com"},
        }
        rows = self.run_probe()
        self.assertEqual(rows["create_runtime"]["error_type"], "response_invalid")
        self.assertNotIn("shape", rows["create_runtime"])

    def test_create_tool_error_classifies_and_lists_without_leaking(self):
        hints = [
            "capacity", "quota", "exhaust", "limit", "too many", "concurrent", "unavailable",
            "not available", "eligib", "permission", "precondition", "deadline",
            "already exists", "invalid", "not found", "billing", "compute unit", "subscription",
        ]
        self.upstream.tool_results["create_runtime"] = {
            "isError": True,
            "content": [
                {"type": "text", "text": " https://error.example/path " + SECRET},
                {"type": "text", "text": "FAILED_PRECONDITION " + " ".join(hints[:9]).upper()},
            ],
            "structuredContent": {
                "message": [" ".join(hints[9:]).upper()],
                "name": "PRIVATE_IDENTIFIER",
                "PRIVATE_KEY": "PRIVATE_IDENTIFIER",
            },
        }
        self.upstream.list_runtimes = lambda _args: {"runtimes": [
            {"name": OTHER_RUNTIME, "runtimeSpec": SPEC},
            {"name": RUNTIME, "runtimeSpec": {**SPEC, "accelerator": "PRIVATE_IDENTIFIER"}},
        ]}
        rows = self.run_probe()
        failure = rows["create_runtime"]
        self.assertEqual(failure["error_type"], "FAILED_PRECONDITION")
        self.assertEqual(failure["spec_label"], "VARIANT_GPU/T4/SHAPE_STANDARD")
        self.assertEqual(failure["error_hints"], hints)
        self.assertEqual(failure["shape"]["structuredContent"]["name"], "str")
        self.assertEqual(rows["list_runtimes"], {
            "stage": "list_runtimes", "result": "pass", "runtime_count_after_failure": 2,
            "runtime_specs": ["VARIANT_GPU/T4/SHAPE_STANDARD", "VARIANT_GPU/other/SHAPE_STANDARD"],
        })
        self.assertEqual(self.upstream.calls[-1], ("list_runtimes", {}))
        self.assertEqual([name for name, _ in self.upstream.calls].count("list_runtimes"), 1)
        self.assertEqual(rows["cleanup"]["cleanup"], "unverified")
        self.assertEqual(self.status, 1)
        output = self.output.getvalue() + self.errors.getvalue()
        for private in ("PRIVATE_IDENTIFIER", "PRIVATE_KEY", "error.example", OTHER_RUNTIME, RUNTIME):
            self.assertNotIn(private, output)

    def run_create_diagnosis(self, **options):
        refresh = self.folder / "refresh"
        refresh.write_text(REFRESH)
        refresh.chmod(0o600)
        return self.run_probe(diagnose_create=True, refresh_path=refresh, **options)

    def test_diagnose_create_lists_all_pages_and_deletes_once(self):
        existing = "runtimes/ptc-0123456789ab-" + "b" * 32
        private_runtime = "runtimes/private-runtime"
        runtime_spec = {**SPEC, "accelerator": "L4"}
        deleted = []

        def create(args):
            self.assertEqual(args["runtime"]["runtimeSpec"], runtime_spec)
            UUID(args["requestId"])
            self.upstream.runtime = "runtimes/" + args["runtimeId"]
            self.assertRegex(self.upstream.runtime, probe.PORTICO_RUNTIME + "$")
            return {"structuredContent": {"runtime": {"name": self.upstream.runtime}}}

        def delete(args):
            self.assertEqual(args, {"name": self.upstream.runtime})
            deleted.append(self.upstream.runtime)
            self.upstream.runtime = None
            return {"content": []}

        def runtimes(args):
            if not args:
                return {"structuredContent": {
                    "runtimes": [{"name": existing, "state": "RUNNING", "runtimeSpec": runtime_spec,
                                  "createTime": "2026-12-10T05:00:00Z"}],
                    "nextPageToken": "private-cursor",
                }}
            self.assertEqual(args, {"pageToken": "private-cursor"})
            names = [private_runtime, self.upstream.runtime]
            return {"structuredContent": {"runtimes": [{"name": name} for name in names if name]}}

        self.upstream.schemas["list_runtimes"]["properties"]["pageToken"] = {"type": "string"}
        def create_session(args):
            self.assertEqual(args, {"parent": self.upstream.runtime})
            return {"structuredContent": {"name": args["parent"] + "/sessions/probe"}}

        def sessions(args):
            self.assertEqual(args, {"parent": self.upstream.runtime})
            return {"structuredContent": {"sessions": []}}

        self.upstream.tool_results.update(
            create_runtime=create, delete_runtime=delete, list_runtimes=runtimes,
            create_session=create_session, list_sessions=sessions,
            get_subscription={"structuredContent": {
                "tier": "PRO", "balance": 15.25, "expireTime": "2026-12-31T00:00:00Z",
                "account": {"email": "person@example.test", "accessToken": "short-secret",
                            "notes": ["ya29.access", "1//refresh", "abc0123456789ABCDxyz987654321"]},
            }},
        )
        rows = self.run_create_diagnosis()
        self.assertEqual(self.status, 0)
        self.assertEqual(len(deleted), 1)
        self.assertEqual(rows["create_runtime"]["runtime"], deleted[0])
        calls = [name for name, _ in self.upstream.calls]
        self.assertEqual(calls[calls.index("create_runtime"):],
                         ["create_runtime", "list_sessions", "create_session", "delete_runtime",
                          "list_runtimes", "list_runtimes"])
        for stage in ("list_sessions", "create_session"):
            self.assertEqual(rows[stage]["result"], "pass")
            self.assertGreaterEqual(rows[stage]["elapsed_s"], 0)
        self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")
        subscription = rows["get_subscription"]["response"]
        self.assertEqual(subscription["balance"], 15.25)
        self.assertEqual(subscription["expireTime"], "2026-12-31T00:00:00Z")
        self.assertEqual(subscription["account"], {
            "email": probe.REDACTED, "accessToken": probe.REDACTED, "notes": [probe.REDACTED] * 3,
        })
        self.assertIn(existing, self.output.getvalue())
        self.assertNotIn(private_runtime, self.output.getvalue())
        self.assertNotIn("private-cursor", self.output.getvalue())
        self.assertEqual([entry["eligible"] for entry in rows["list_runtime_specs"]["response"]["runtimeSpecs"]],
                         [True, True, False])

    def test_diagnose_create_reconciles_failed_session_create(self):
        def create_runtime(args):
            self.upstream.runtime = "runtimes/" + args["runtimeId"]
            return {"structuredContent": {"runtime": {"name": self.upstream.runtime}}}

        def create_session(args):
            self.assertEqual(args["parent"], self.upstream.runtime)
            self.upstream.session = args["parent"] + "/sessions/private-session"
            failure = {"message": "Kernel warming up", "apiKey": "private-key", "padding": "不足 " * 2000}
            return {"isError": True, "content": [{"type": "text", "text": json.dumps(failure)}]}

        def sessions(args):
            self.assertEqual(args, {"parent": self.upstream.runtime})
            rows = [{"name": self.upstream.session}] if self.upstream.session else []
            return {"structuredContent": {"sessions": rows}}

        def delete_runtime(args):
            self.assertEqual(args, {"name": self.upstream.runtime})
            self.upstream.runtime = self.upstream.session = None
            return {"content": []}

        self.upstream.tool_results.update(create_runtime=create_runtime, create_session=create_session,
                                          list_sessions=sessions, delete_runtime=delete_runtime)
        with patch.object(probe, "sleep") as wait:
            rows = self.run_create_diagnosis()
        wait.assert_called_once_with(2)
        self.assertEqual(self.status, 0)
        self.assertEqual(rows["create_session"]["result"], "pass")
        self.assertTrue(rows["create_session"]["recovered_from_list"])
        failures = [row for row in map(json.loads, self.output.getvalue().splitlines())
                    if row["stage"] == "create_session" and row["result"] == "fail"]
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0]["error_body_truncated"])
        self.assertLessEqual(len(failures[0]["error_body"].encode()), 4096)
        self.assertIn("Kernel warming up", failures[0]["error_body"])
        self.assertNotIn("private-key", self.output.getvalue())
        self.assertEqual([name for name, _ in self.upstream.calls if name.endswith("_session")
                          or name == "list_sessions"], ["list_sessions", "create_session", "list_sessions"])

    def test_diagnose_create_redacts_and_bounds_failure_body(self):
        failure = {
            "status": "FAILED_PRECONDITION", "code": 9, "message": "Insufficient compute units",
            "details": [{"reason": "INSUFFICIENT_COMPUTE_UNITS", "owner": "person@example.test",
                         "apiKey": "secret-key", "note": "ya29.fake 1//fake abc0123456789ABCDxyz987654321",
                         "padding": "不足 " * 2000}],
        }
        self.upstream.tool_results["create_runtime"] = {
            "isError": True, "content": [{"type": "text", "text": json.dumps(failure)}],
        }
        rows = self.run_create_diagnosis(accelerator="A100")
        self.assertEqual(self.status, 1)
        row = rows["create_runtime"]
        self.assertTrue(row["error_body_truncated"])
        self.assertLessEqual(len(row["error_body"].encode()), 4096)
        self.assertGreaterEqual(len(row["error_body"].encode()), 4093)
        for expected in ("FAILED_PRECONDITION", '"code": 9', "Insufficient compute units", "INSUFFICIENT_COMPUTE_UNITS"):
            self.assertIn(expected, row["error_body"])
        for private in ("person@example.test", "secret-key", "ya29.fake", "1//fake", "abc0123456789ABCDxyz987654321"):
            self.assertNotIn(private, self.output.getvalue())
        creates = [args for name, args in self.upstream.calls if name == "create_runtime"]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0]["runtime"]["runtimeSpec"]["accelerator"], "A100")
        self.assertNotIn("delete_runtime", rows)

    def test_diagnose_create_deadline_is_single_attempt_and_cleans_up(self):
        def create(args):
            self.upstream.runtime = "runtimes/" + args["runtimeId"]
            return {"isError": True, "content": [{"type": "text", "text": "DEADLINE_EXCEEDED"}]}

        def delete(args):
            self.assertEqual(args, {"name": self.upstream.runtime})
            self.upstream.runtime = None
            return {"content": []}

        self.upstream.tool_results.update(create_runtime=create, delete_runtime=delete)
        rows = self.run_create_diagnosis()
        self.assertEqual(self.status, 1)
        self.assertEqual(rows["create_runtime"]["error_type"], "DEADLINE_EXCEEDED")
        self.assertFalse(rows["create_runtime"]["error_body_truncated"])
        self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")
        self.assertEqual(sum(name == "create_runtime" for name, _ in self.upstream.calls), 1)

    def test_list_only_reports_specs_without_running_other_tools(self):
        for use_refresh in (False, True):
            with self.subTest(use_refresh=use_refresh):
                self.setUp()
                refresh_path = self.client.with_name("refresh") if use_refresh else None
                if refresh_path:
                    probe.save_refresh_token(refresh_path, REFRESH)
                self.upstream.list_runtimes = lambda _args: {"runtimes": [{
                    "name": "runtimes/PRIVATE_IDENTIFIER", "runtimeSpec": SPEC,
                    "connectionInfo": {"url": "https://private.example", "token": SECRET},
                }]}
                rows = self.run_probe(list_only=True, refresh_path=refresh_path)
                self.assertEqual(self.status, 0)
                self.assertEqual(self.upstream.calls, [
                    ("initialize", {}), ("notifications/initialized", {}), ("list_runtimes", {}),
                ])
                self.assertEqual(len(self.upstream.token_forms), 1)
                self.assertEqual(rows["list_runtimes"], {
                    "stage": "list_runtimes", "result": "pass",
                    "runtime_count": 1, "runtime_specs": ["VARIANT_GPU/T4/SHAPE_STANDARD"],
                })
                self.assertNotIn("PRIVATE_IDENTIFIER", self.output.getvalue())

    def test_list_only_classifies_structured_tool_error(self):
        self.upstream.tool_results["list_runtimes"] = {
            "isError": True, "structuredContent": {"message": ["UNAVAILABLE " + SECRET]},
        }
        rows = self.run_probe(list_only=True)
        self.assertEqual(self.status, 1)
        self.assertEqual(rows["list_runtimes"]["error_type"], "UNAVAILABLE")
        self.assertEqual(rows["list_runtimes"]["error_hints"], ["unavailable"])
        self.assertEqual(self.upstream.calls, [
            ("initialize", {}), ("notifications/initialized", {}), ("list_runtimes", {}),
        ])

    def test_invalid_spec_accelerator_is_rejected_before_oauth(self):
        for value in ("", "t4", "4T", "_T4", "T-4", "T4\n", "A" * 33):
            with self.subTest(value=value):
                self.setUp()
                rows = self.run_probe(accelerator=value)
                self.assertEqual(rows["arguments"]["error_type"], "arguments_invalid")
                self.assertEqual(self.status, 2)
                self.assertEqual(self.upstream.token_forms, [])

    def test_execution_mismatch_reports_shape(self):
        self.upstream.execute_code = lambda _args: {"stdout": SECRET}
        rows = self.run_probe()
        self.assertEqual(rows["execute_code"]["error_type"], "execution_mismatch")
        self.assertEqual(rows["execute_code"]["shape"]["structuredContent"], {"stdout": "str"})
        self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")

    def test_empty_runtime_list_verifies_deletion(self):
        for result in (
            {"structuredContent": {}},
            {"content": [{"type": "text", "text": "{}"}]},
            {"content": []},
        ):
            with self.subTest(result=result):
                self.setUp()
                self.upstream.tool_results["list_runtimes"] = result
                rows = self.run_probe()
                self.assertFalse(rows["create_runtime"]["listed"])
                self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")
                self.assertNotIn("cleanup", rows)
                self.assertEqual(self.status, 0)

    def test_empty_session_list_reports_missing_and_verifies_deletion(self):
        self.upstream.tool_results["list_sessions"] = {"structuredContent": {}}
        rows = self.run_probe()
        self.assertEqual(rows["list_sessions"]["error_type"], "session_missing")
        self.assertEqual(rows["delete_session"]["result"], "pass")
        self.assertEqual(rows["verify_session_deleted"]["result"], "pass")
        self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")

    def test_list_verification_requires_expected_field_and_complete_page(self):
        for field in ("sessions", "runtimes"):
            for error, payload in (
                ("response_invalid", {"unexpected": []}),
                ("response_invalid", {"unexpected": [], "nextPageToken": SECRET}),
                ("response_invalid", {field: None}),
                ("listing_incomplete", {field: [], "nextPageToken": SECRET}),
                ("listing_incomplete", {"nextPageToken": SECRET}),
            ):
                with self.subTest(field=field, error=error):
                    self.setUp()
                    tool = "list_" + field
                    original = getattr(self.upstream, tool)
                    setattr(self.upstream, tool, lambda args: (
                        original(args) if field == "sessions" and self.upstream.session else payload
                    ))
                    rows = self.run_probe()
                    stage = "verify_" + field[:-1] + "_deleted"
                    self.assertEqual(rows[stage]["error_type"], error)
                    self.assertIn("shape", rows[stage])
                    self.assertEqual(rows["delete_runtime"]["result"], "pass")
                    self.assertEqual([args for name, args in self.upstream.calls if name == tool],
                                     [{"parent": RUNTIME}] * 2 if field == "sessions" else [{}, {}])

    def test_cleanup_unverified(self):
        self.upstream.endless_runtime = True
        rows = self.run_probe()
        self.assertEqual(rows["verify_runtime_deleted"]["error_type"], "resource_still_present")
        self.assertEqual(rows["cleanup"]["cleanup"], "unverified")
        self.assertIn("Check Colab and stop the runtime", self.errors.getvalue())
        self.assertIsNone(rows["summary"]["compute_estimate_seconds"])

    def test_failed_delete_or_list_reports_unverified(self):
        for stage in ("delete_runtime", "list_runtimes"):
            with self.subTest(stage=stage):
                self.setUp()
                self.upstream.fail_at = stage
                rows = self.run_probe()
                self.assertEqual(rows["cleanup"]["cleanup"], "unverified")
                self.assertEqual(rows["verify_runtime_deleted"]["result"], "fail")
                if stage == "delete_runtime":
                    self.assertIn("shape", rows[stage])
                self.assertIn("shape", rows["verify_runtime_deleted"])

    def test_sigint_and_sigterm_finish_cleanup(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                self.setUp()
                self.upstream.interrupt_on_create = sig
                rows = self.run_probe()
                self.assertEqual(rows["get_runtime"]["error_type"], "interrupted")
                self.assertEqual(rows["verify_runtime_deleted"]["result"], "pass")
                self.assertNotIn("create_session", dict(self.upstream.calls))
                self.assertEqual(self.status, 1)

    def test_client_permissions_and_token_endpoint(self):
        for mode in (0o644, 0o700, 0o200):
            with self.subTest(mode=mode):
                self.client.chmod(mode)
                with self.assertRaisesRegex(probe.ProbeError, "^client_file_invalid$"):
                    probe.read_client(self.client)
        self.client.chmod(0o400)
        self.assertEqual(probe.read_client(self.client)["client_id"], CLIENT["client_id"])
        self.client.chmod(0o600)
        self.client.write_text(json.dumps({"installed": {**CLIENT, "token_uri": SECRET}}))
        with self.assertRaisesRegex(probe.ProbeError, "^token_endpoint_invalid$"):
            probe.read_client(self.client)

    def test_client_rejects_symlink_directory_fifo_and_wrong_owner(self):
        symlink = self.folder / "link"
        symlink.symlink_to(self.client)
        fifo = self.folder / "fifo"
        os.mkfifo(fifo, 0o600)
        for path in (self.folder, symlink, fifo):
            with self.subTest(path=path), self.assertRaisesRegex(
                probe.ProbeError, "^client_file_invalid$",
            ):
                probe.read_client(path)
        with patch.object(probe.os, "getuid", return_value=self.client.stat().st_uid + 1):
            with self.assertRaisesRegex(probe.ProbeError, "^client_file_invalid$"):
                probe.read_client(self.client)

    def test_token_save_refuses_existing_file_and_symlink(self):
        path = self.folder / "refresh"
        path.write_text("keep")
        link = self.folder / "link"
        link.symlink_to(path)
        for destination in (path, link):
            with self.subTest(destination=destination), self.assertRaises(FileExistsError):
                probe.save_refresh_token(destination, REFRESH)
        self.assertEqual(path.read_text(), "keep")

    def test_response_shape_redacts_values_and_parses_mcp_text(self):
        payload = {
            "url": "https://private.example.com",
            "token": "abcDEF-012345",
            "id": "runtime123",
            "long": "A" * 65,
            "tier": "SUBSCRIPTION_TIER_PRO",
            "specs": ["T4", "VARIANT_GPU", 42, "UNSAMPLED"],
            "eligible": False,
            "extra": None,
        }
        shape = probe.response_shape({
            "structuredContent": payload,
            "content": [{"type": "text", "text": json.dumps(payload)},
                        {"type": "text", "text": "NOT_JSON"}],
        })
        expected = {
            "url": "str", "token": "str", "id": "str", "long": "str",
            "tier": "SUBSCRIPTION_TIER_PRO",
            "specs": {"length": 4, "items": ["T4", "VARIANT_GPU", "num"],
                      "keys_union": [], "key_sets": 0},
            "eligible": "bool", "extra": "null",
        }
        self.assertEqual(shape, {
            "structuredContent": expected,
            "content": {"length": 2, "items": [{"type": "str", "text": expected},
                                               {"type": "str", "text": "str"}],
                        "keys_union": ["text", "type"], "key_sets": 1},
        })

    def test_response_shape_limits_depth_keys_and_size(self):
        shape = probe.response_shape({f"key{i}": i for i in range(probe.MAX_SHAPE_KEYS + 1)})
        self.assertEqual(len(shape), probe.MAX_SHAPE_KEYS + 1)
        self.assertTrue(shape["truncated"])
        keys = [f"key{i:02}" for i in range(probe.MAX_SHAPE_KEYS + 1)]
        shape = probe.response_shape([0, None, "str", *[{key: 0} for key in keys]])
        self.assertEqual(shape["keys_union"], keys[:probe.MAX_SHAPE_KEYS])
        self.assertEqual(shape["key_sets"], len(keys))
        self.assertTrue(shape["truncated"])
        deep = "HIDDEN"
        for _ in range(probe.MAX_SHAPE_DEPTH):
            deep = {"nested": deep}
        shape = probe.response_shape(deep)
        for _ in range(probe.MAX_SHAPE_DEPTH):
            shape = shape["nested"]
        self.assertEqual(shape, {"truncated": True})
        large = {str(i): {chr(65 + j) * 128: "Z" * 64 for j in range(24)}
                 for i in range(24)}
        encoded = json.dumps(probe.response_shape(large))
        self.assertLessEqual(len(encoded), probe.MAX_SHAPE_BYTES)
        self.assertIn('"truncated": true', encoded)

    def test_dry_run_stops_at_specs_and_limits_schemas(self):
        self.upstream.schemas["execute_code"]["description"] = "x" * probe.MAX_SCHEMA_BYTES
        rows = self.run_probe(dry_run=True)
        self.assertEqual(self.status, 0)
        self.assertEqual(rows["summary"]["result"], "pass")
        self.assertTrue(rows["summary"]["dry_run"])
        self.assertEqual(rows["summary"]["lifecycle"], "skip")
        self.assertEqual(rows["get_subscription"]["tier"], "SUBSCRIPTION_TIER_PRO")
        self.assertEqual(rows["tools_list"]["tool_schemas"]["execute_code"], {"truncated": True})
        self.assertEqual([tool for tool, _ in self.upstream.calls], [
            "initialize", "notifications/initialized", "tools/list", "get_subscription",
            "list_runtime_specs",
        ])
        self.assertEqual(len(self.upstream.token_forms), 1)

    def test_dry_run_keeps_shape_on_unrecognized_specs(self):
        self.upstream.list_runtime_specs = lambda _args: {"unknownField": [SPEC]}
        rows = self.run_probe(dry_run=True)
        self.assertEqual(self.status, 1)
        self.assertEqual(rows["list_runtime_specs"]["error_type"], "response_invalid")
        self.assertIn("unknownField", rows["list_runtime_specs"]["shape"]["structuredContent"])
        self.assertEqual(self.upstream.calls[-1][0], "list_runtime_specs")

    def test_refresh_token_file_starts_without_consent(self):
        path = self.folder / "refresh"
        probe.save_refresh_token(path, REFRESH)
        rows = self.run_probe(refresh_path=path, dry_run=True)
        self.assertEqual(self.status, 0)
        self.assertTrue(rows["oauth"]["scope_ok"])
        self.assertEqual(self.errors.getvalue(), "")
        self.assertEqual([form["grant_type"] for form in self.upstream.token_forms],
                         ["refresh_token"])

    def test_refresh_token_tls_verification_failure_is_redacted(self):
        path = self.folder / "refresh"
        probe.save_refresh_token(path, REFRESH)
        error = URLError(ssl.SSLCertVerificationError(1, SECRET))
        with patch.object(self.upstream, "open", side_effect=error) as open_request:
            rows = self.run_probe(refresh_path=path)

        open_request.assert_called_once()
        self.assertEqual(self.status, 1)
        self.assertEqual(rows["oauth"], {
            "stage": "oauth", "result": "fail",
            "error_type": "tls_verify_failed", "scope_ok": False,
        })
        self.assertEqual(self.errors.getvalue(), "")

    def test_other_url_errors_remain_io_errors(self):
        self.assertEqual(probe.classify(URLError(TimeoutError(SECRET))), "io_error")
        self.assertEqual(probe.classify(URLError(ssl.SSLError(1, SECRET))), "io_error")

    def test_refresh_token_file_rejects_unsafe_files_and_invalid_contents(self):
        path = self.folder / "refresh"
        probe.save_refresh_token(path, REFRESH)
        link = self.folder / "link"
        link.symlink_to(path)
        fifo = self.folder / "fifo"
        os.mkfifo(fifo, 0o600)
        path.chmod(0o400)
        self.assertEqual(probe.read_refresh_token(path), REFRESH)
        path.chmod(0o644)
        rows = self.run_probe(refresh_path=path)
        self.assertEqual(rows["oauth"]["error_type"], "refresh_token_file_invalid")
        self.assertFalse(self.upstream.token_forms)
        path.chmod(0o600)
        with patch.object(probe.os, "getuid", return_value=path.stat().st_uid + 1):
            with self.assertRaisesRegex(probe.ProbeError, "^refresh_token_file_invalid$"):
                probe.read_refresh_token(path)
        path.write_bytes(b"two\nlines\n")
        for invalid in (path, link, fifo, self.folder, self.folder / "missing"):
            with self.subTest(path=invalid), self.assertRaisesRegex(
                probe.ProbeError, "^refresh_token_file_invalid$",
            ):
                probe.read_refresh_token(invalid)

    def test_refresh_token_file_and_save_are_mutually_exclusive(self):
        path = self.folder / "refresh"
        rows = self.run_probe(refresh_path=path, save_path=path)
        self.assertEqual(self.status, 2)
        self.assertEqual(rows["arguments"]["error_type"], "arguments_invalid")
        self.assertFalse(self.upstream.token_forms)
        self.assertFalse(path.exists())

    def test_host_pattern(self):
        examples = {
            "https://3b7d7.prod.colab.dev:987/path?q=private": "*.prod.colab.dev",
            "https://a1b2-c3.prod.colab.dev": "*.prod.colab.dev",
            "https://8080-gpu-x9.googleusercontent.com": "*.googleusercontent.com",
            "https://abc.example.org": "abc.example.org",
            "https://abcd.BEEF.runtime-id.Prod.Colab.Dev.": "abcd.beef.*.prod.colab.dev",
            f"https://{'a' * 63}.{'b' * 64}.example.org": f"{'a' * 63}.*.example.org",
        }
        for url, expected in examples.items():
            with self.subTest(url=url):
                self.assertEqual(probe.host_pattern(url), expected)
        for url in ("https:///path", "https://a..dev", "file://colab.dev"):
            with self.subTest(url=url), self.assertRaises(probe.ProbeError):
                probe.host_pattern(url)

    def test_host_pattern_ip_addresses(self):
        for url in (
            "https://user:password@127.0.0.1:9000/path",
            "https://[2001:DB8::1]:8000/path",
        ):
            with self.subTest(url=url):
                self.assertEqual(probe.host_pattern(url), "ip")


if __name__ == "__main__":
    unittest.main()
