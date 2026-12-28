"""Run pinned Pi with read/write enabled against a broker with a synthetic Go upstream."""

from dataclasses import replace
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from portico.broker import Broker, Config
from lanes.registration import ROOT, source_snapshot
from presets.openai_compatible.codec import GO_ROUTE
from portico.contracts import ErrorCode, ProviderFailure, ToolCall
from presets.openai_compatible.codec import GO_METHOD, GO_URL
from portico.public import PublicService, json_bytes
from tests.http_support import SyntheticAuth


MODEL = "glm-5.3-flash"
SEED = "Portico smoke: 41"
EXPECTED = "Portico smoke: 42\n"
DONE = "PORTICO_SMOKE_OK"


def sse_frames(*frames):
    return b"".join(b"data: " + json_bytes(frame) + b"\n\n" for frame in frames) + b"data: [DONE]\n\n"


def choice(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def tool_sse(call):
    # Feed a split JSON argument through the public adapter's SSE accumulator.
    first = {"index": 0, "id": call.id, "type": "function",
             "function": {"name": call.name, "arguments": call.arguments[:5]}}
    rest = {"index": 0, "function": {"arguments": call.arguments[5:]}}
    return sse_frames(choice({"role": "assistant", "tool_calls": [first]}), choice({"tool_calls": [rest]}),
                      choice({}, "tool_calls"), {"choices": [], "usage": {"total_tokens": 3}})


class SmokeUpstream:
    def send(self, sealed):
        sealed.timeout()
        body = json.loads(sealed.body)
        if ((sealed.lane_id, sealed.method, sealed.url) != (GO_ROUTE, GO_METHOD, GO_URL)
                or body["model"] != MODEL or body.get("stream") is not True
                or {tool["function"]["name"] for tool in body["tools"]} != {"read", "write"}):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        results = [message for message in body["messages"] if message["role"] == "tool"]
        ids = [result["tool_call_id"] for result in results]
        if not ids:
            return tool_sse(ToolCall("call_read", "read", '{"path":"input.txt"}'))
        if ids == ["call_read"] and SEED in results[0]["content"]:
            return tool_sse(ToolCall("call_write", "write",
                                     json.dumps({"path": "output.txt", "content": EXPECTED})))
        if ids == ["call_read", "call_write"]:
            return sse_frames(choice({"content": DONE}), choice({}, "stop"),
                              {"choices": [], "usage": {"total_tokens": 3}})
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)


def smoke(pi):
    token = token_urlsafe(32)
    config = Config(token)
    agent_config = json.loads((ROOT / "clients/pi/models.json").read_text(encoding="utf-8"))
    provider = agent_config["providers"]["portico"]
    provider["models"] = [model for model in provider["models"] if model["id"] == MODEL]
    provider["compat"]["supportsStrictMode"] = False

    def synthetic_surrogate(request, *_args, **_kwargs):
        request.add_unredirected_header("Authorization", "Bearer synthetic-pi-tools-smoke")

    snapshot = source_snapshot()
    preset = snapshot.seats[MODEL].preset
    auth = SyntheticAuth(SmokeUpstream(), synthetic_surrogate, snapshot)
    go = preset.codec(auth, timeout=config.total_timeout, response_limit=config.upstream_limit,
                      output_limit=config.output_limit, snapshot=snapshot, planner=None, egress=None,
                      preset=preset)
    catalog = replace(snapshot.catalog, models=tuple(model for model in snapshot.catalog.models
                                                    if model.lane_id == GO_ROUTE))
    service = PublicService(catalog, {GO_ROUTE: go},
                            session="synthetic-pi-session", image_limit=config.image_limit,
                            output_limit=config.output_limit, local_token=token, presets={GO_ROUTE: preset.chat})
    with TemporaryDirectory(prefix="portico-pi-smoke-") as tmp:
        root = Path(tmp)
        agent_dir, task_dir = root / "agent", root / "task"
        agent_dir.mkdir()
        task_dir.mkdir()
        (agent_dir / "models.json").write_bytes(json_bytes(agent_config))
        (task_dir / "input.txt").write_text(SEED + "\n", encoding="utf-8")
        env = {"HOME": str(root), "PATH": os.defpath, "PI_CODING_AGENT_DIR": str(agent_dir),
               "PORTICO_LOCAL_TOKEN": token}
        version = subprocess.check_output([pi, "--version"], env=env, cwd=task_dir, text=True, timeout=15)
        if version.strip() != "0.85.1":
            raise ValueError("Pi v0.85.1 is required")
        with Broker(config, service) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                result = subprocess.run(
                    [pi, "--offline", "--no-approve", "--no-extensions", "--no-skills",
                     "--no-prompt-templates", "--no-context-files", "--no-session", "--tools", "read,write",
                     "--provider", "portico", "--model", MODEL, "-p",
                     "Read input.txt, add one to the number, write output.txt, and report success."],
                    env=env, cwd=task_dir, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45,
                )
            finally:
                server.shutdown()
                worker.join()
        output = task_dir / "output.txt"
        if result.returncode or DONE not in result.stdout or not output.is_file() or output.read_bytes() != EXPECTED.encode():
            raise ValueError(f"Pi did not complete the smoke task (exit {result.returncode})")


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError("pass the path to the Pi v0.85.1 executable")
        smoke(str(Path(sys.argv[1]).resolve(strict=True)))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Pi tools smoke failed ({type(error).__name__}): {error}")
    print("Pi v0.85.1 completed read, write, and final reply")
