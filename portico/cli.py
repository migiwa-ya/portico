"""Read one JSON request and dispatch through the selected CLI transport."""

import os
import re
import socket
import sys
from time import monotonic

from .broker import Config
from .contracts import ErrorCode, ProviderFailure
from .managed import IDENTIFIER
from .operation import OperationResult
from .public import CHAT_PATH, ERROR_STATUS, FINISH_REASONS, JSON_TYPE, SSE_TYPE, json_bytes, parse_tool_calls, read_json
from .wire import ConnectionClosed, SocketIO, WireError, content_length, remaining


TYPED_BODY_LIMIT = 16 * 1024 * 1024


def _envelope(*, error=None, reply=None, usage=None, finish=None, details=None):
    result = {"status": "error" if error else "ok", "reply": reply, "usage": usage,
            "finish_reason": finish, "error_code": error.value if error else None}

    if details is not None:
        result["error_details"] = details
    return result


def _body_limit_failure(size, limit, *, truncated=False):
    size_key = "body_bytes_at_least" if truncated else "body_bytes"
    return ProviderFailure(ErrorCode.INVALID_REQUEST, details={
        "reason": "body_too_large", size_key: size, "limit_bytes": limit,
    })


def _decode_success(body, content_type):
    tools = []
    if content_type == JSON_TYPE.encode():
        event = read_json(body)
        choice, = event["choices"]
        reply = choice["message"]["content"]
        tools = choice["message"].get("tool_calls", [])
        finish = choice["finish_reason"]
        usage = event["usage"]
        model = event.get("upstream_model")
    elif content_type == SSE_TYPE.encode():
        frames = body.split(b"\n\n")
        if len(frames) not in (4, 5) or frames[-2:] != [b"data: [DONE]", b""]:
            raise WireError()
        if any(not frame.startswith(b"data: ") for frame in frames[:-2]):
            raise WireError()
        delta, end, *tail = (read_json(frame[6:]) for frame in frames[:-2])
        delta_choice, = delta["choices"]
        end_choice, = end["choices"]
        reply = delta_choice["delta"]["content"]
        indexed_calls = delta_choice["delta"].get("tool_calls", [])
        if not isinstance(indexed_calls, list):
            raise WireError()
        for index, tool in enumerate(indexed_calls):
            if not isinstance(tool, dict) or type(tool.get("index")) is not int or tool["index"] != index:
                raise WireError()
            tools.append({key: value for key, value in tool.items() if key != "index"})
        finish = end_choice["finish_reason"]
        if delta_choice["finish_reason"] is not None or end_choice["delta"] != {}:
            raise WireError()
        if tail and tail[0]["choices"] != []:
            raise WireError()
        usage = tail[0]["usage"] if tail else None
        model = delta.get("upstream_model")
        if any(frame.get("upstream_model") != model for frame in (end, *tail)):
            raise WireError()
    else:
        raise WireError()
    calls = parse_tool_calls(tools)
    if calls and reply is None:
        reply = ""
    allowed_finishes = ("tool_calls",) if calls else FINISH_REASONS
    if not isinstance(reply, str) or finish not in allowed_finishes or (usage is not None and not isinstance(usage, dict)):
        raise WireError()
    result = _envelope(reply=reply, usage=usage, finish=finish)
    if model is not None:
        if not isinstance(model, str) or not IDENTIFIER.fullmatch(model):
            raise WireError()
        result["upstream_model"] = model
    if calls:
        result["tool_calls"] = [call.wire() for call in calls]
    return result


def _exchange(body, config):
    deadline = monotonic() + config.total_timeout
    with socket.create_connection(config.address, min(config.connect_timeout, remaining(deadline))) as sock:
        connection = SocketIO(sock)
        head = (f"POST {CHAT_PATH} HTTP/1.1\r\nHost: {config.authority}\r\n"
                f"Authorization: Bearer {config.token}\r\nContent-Type: {JSON_TYPE}\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n")
        connection.send(head.encode("ascii") + body, deadline)
        start, headers = connection.head(deadline)
        match = re.fullmatch(rb"HTTP/1\.1 ([1-5][0-9]{2}) [A-Za-z ]+", start)
        types = headers.get(b"content-type", [])
        if not match or len(types) != 1 or b"transfer-encoding" in headers:
            raise WireError()
        status = int(match[1])
        data = connection.body(content_length(headers, config.output_limit), deadline)
    return _decode_response(status, types[0], data, request_size=len(body))


def _decode_response(status, content_type, data, *, request_size):
    if status == 200:
        return _decode_success(data, content_type)
    if content_type != JSON_TYPE.encode():
        raise WireError()
    payload = read_json(data)
    error = payload["error"]
    code = ErrorCode(error["code"])
    if ERROR_STATUS[code] != status and (status, code) != (413, ErrorCode.INVALID_REQUEST):
        raise WireError()
    if status == 413 and isinstance(error.get("message"), str):
        match = re.fullmatch(rf"Request body is {request_size} bytes and exceeds the ([1-9][0-9]{{0,19}})-byte limit",
                             error["message"])
        if match and (limit := int(match[1])) < request_size:
            failure = _body_limit_failure(request_size, limit)
            return _envelope(error=code, details=failure.details)
    details = payload.get("error_details") if code == ErrorCode.INVALID_REQUEST else None
    return _envelope(error=code, details=details)


def run(argv, stdin, stdout, env, *, invoke_cli=None,
        config_factory=Config.from_env, chat_config_factory=None):
    if argv:
        result = _envelope(error=ErrorCode.INVALID_REQUEST)
    elif invoke_cli is None and not env.get("PORTICO_LOCAL_TOKEN") and "PORTICO_LOCAL_TOKEN_FILE" not in env:
        result = _envelope(error=ErrorCode.CREDENTIAL_UNAVAILABLE)
    else:
        try:
            config = config_factory(env, allow_missing_token=not env.get("PORTICO_LOCAL_TOKEN"))
            chat_config = config
            chat_failure = None
            if chat_config_factory is not None:
                try:
                    chat_config = chat_config_factory(env, allow_missing_token=config.allow_missing_token)
                except ProviderFailure as failure:
                    chat_failure = failure
                except ValueError:
                    chat_failure = ProviderFailure(ErrorCode.INVALID_REQUEST)
            typed_limit = chat_config.body_limit
            if invoke_cli is not None:
                typed_limit = min(TYPED_BODY_LIMIT, int(env.get("PORTICO_BODY_LIMIT", TYPED_BODY_LIMIT)))
            read_limit = max(chat_config.body_limit, typed_limit)
            body = stdin.read(read_limit + 1)
        except (TypeError, ValueError, OSError, OverflowError):
            result = _envelope(error=ErrorCode.INVALID_REQUEST)
        else:
            try:
                if not body:
                    raise ProviderFailure(ErrorCode.INVALID_REQUEST)
                if len(body) > read_limit:
                    raise _body_limit_failure(len(body), read_limit, truncated=True)
                try:
                    payload = read_json(body)
                except (ValueError, RecursionError):
                    payload = None
                if isinstance(payload, dict) and "operation" in payload:
                    if invoke_cli is None:
                        raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
                    if len(body) > typed_limit:
                        raise _body_limit_failure(len(body), typed_limit)
                    reply = invoke_cli(payload, config)
                    if not isinstance(reply, OperationResult):
                        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
                    result = {"operation": payload["operation"], "model": payload["model"],
                              "result": reply.result, "usage": reply.usage}
                elif len(body) > chat_config.body_limit:
                    raise _body_limit_failure(len(body), chat_config.body_limit)
                elif chat_failure is not None:
                    raise chat_failure
                elif not chat_config.token:
                    result = _envelope(error=ErrorCode.CREDENTIAL_UNAVAILABLE)
                else:
                    result = _exchange(body, chat_config)
            except ProviderFailure as failure:
                result = _envelope(error=failure.code, details=failure.details)
            except (TimeoutError, socket.timeout):
                result = _envelope(error=ErrorCode.REQUEST_TIMEOUT)
            except (OSError, EOFError, ConnectionClosed, KeyError, TypeError, ValueError, RuntimeError):
                result = _envelope(error=ErrorCode.UPSTREAM_FAILURE)
    stdout.write(json_bytes(result) + b"\n")
    return 0 if result.get("status") == "ok" or "operation" in result else 1


def main():
    return run(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer, os.environ)


if __name__ == "__main__":
    sys.exit(main())
