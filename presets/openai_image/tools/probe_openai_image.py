#!/usr/bin/env python3
"""Check the OpenAI Images API and record response metadata."""

import argparse
import base64
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from getpass import GetPassWarning, getpass
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
from time import monotonic
from uuid import uuid4
import warnings
import zlib

# Direct execution from an unpacked source archive.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from lanes.api.http_transport import UrllibTransport
from lanes.api.worker_http import ExactHttpRequest, checked_operation_result
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico.credentials import RESPONSE_SECRET_MAX, contains_any_credential, contains_binary_credential
from portico.operation import OperationResult

BINDINGS = {
    "models": ("GET", "https://api.openai.com/v1/models"),
    "generate": ("POST", "https://api.openai.com/v1/images/generations"),
    "edit": ("POST", "https://api.openai.com/v1/images/edits"),
}
PROMPTS = {
    "generate": "Draw a red square centered on a white background.",
    "edit": "Change the red square to a blue square and keep the white background.",
}
PNG = b"\x89PNG\r\n\x1a\n"
MIB = 1024 * 1024
IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\[\]-]{0,255}")


def png_metadata(image):
    if not image.startswith(PNG):
        raise ValueError
    offset = len(PNG)
    dimensions = None
    has_data = False
    while offset + 12 <= len(image):
        length, kind = struct.unpack_from(">I4s", image, offset)
        end = offset + 12 + length
        if end > len(image):
            break
        checksum, = struct.unpack_from(">I", image, end - 4)
        if zlib.crc32(memoryview(image)[offset + 4:end - 4]) != checksum:
            break
        if dimensions is None:
            if kind != b"IHDR" or length != 13:
                break
            width, height = struct.unpack_from(">II", image, offset + 8)
            if not (0 < width < 2**31 and 0 < height < 2**31):
                break
            dimensions = {"width": width, "height": height, "bytes": len(image)}
        if kind == b"IDAT":
            has_data = True
        if kind == b"IEND" and length == 0 and has_data and end == len(image):
            return dimensions
        offset = end
    raise ValueError


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def synthetic_png():
    white, red = b"\xff\xff\xff", b"\xff\x00\x00"
    margin = b"\0" + white * 512
    square = b"\0" + white * 128 + red * 256 + white * 128
    pixels = margin * 128 + square * 256 + margin * 128
    return (PNG + chunk(b"IHDR", struct.pack(">IIBBBBB", 512, 512, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def multipart(fields, images, image_field):
    boundary = uuid4().hex
    while any(boundary.encode() in image for image in images):
        boundary = uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                     f'{value}\r\n'.encode())
    for index, image in enumerate(images, 1):
        parts.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="{image_field}"; '
                      f'filename="reference-{index}.png"\r\nContent-Type: image/png\r\n\r\n'.encode(),
                      image, b"\r\n"))
    parts.append(f"--{boundary}--\r\n".encode())
    return f"multipart/form-data; boundary={boundary}", b"".join(parts)


def identifier(value):
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None


def token_count(value):
    return type(value) is int and value >= 0


def numeric_usage(value):
    if isinstance(value, dict):
        return all(identifier(name) and numeric_usage(count) for name, count in value.items())
    return value is None or token_count(value) or (type(value) is float and 0 <= value < float("inf"))


def load_prices(path):
    if path is None:
        return None
    table = json.loads(path.read_text(), parse_float=Decimal)
    if not identifier(table["version"]):
        raise ValueError
    rates = table["usd_per_million_tokens"]
    if not isinstance(rates, dict) or not rates:
        raise ValueError
    parsed = {}
    for name, value in rates.items():
        if not all(identifier(part) for part in name.split(".")) or isinstance(value, bool):
            raise ValueError
        rate = Decimal(value)
        if not rate.is_finite() or rate < 0:
            raise ValueError
        parsed[name] = rate
    return table["version"], parsed


def estimate(usage, prices):
    _, rates = prices
    cost = Decimal(0)
    for path, rate in rates.items():
        count = usage
        for key in path.split("."):
            count = count.get(key) if isinstance(count, dict) else None
        if not token_count(count):
            return None
        cost += rate * count
    return str(cost / 1_000_000)


def model_metadata(data):
    models = []
    for item in data:
        if isinstance(item, dict) and identifier(item.get("id")) and "image" in item["id"].lower():
            # Keep API catalog metadata with identifier or numeric values.
            models.append({key: value for key, value in item.items()
                           if identifier(key) and (identifier(value) or token_count(value))})
    return models


def image_metadata(data, key):
    images, metadata = [], []
    for item in data:
        image = base64.b64decode(item["b64_json"], validate=True)
        if contains_binary_credential(image, key):
            raise ValueError
        info = png_metadata(image)
        revised = item.get("revised_prompt")
        if revised is not None and not isinstance(revised, str):
            raise ValueError
        info.update(revised_prompt_present=isinstance(revised, str),
                    revised_prompt_chars=len(revised) if isinstance(revised, str) else None)
        images.append(image)
        metadata.append(info)
    return images, metadata


def checked(record, key, body=b""):
    checked_operation_result(OperationResult(record, {}), body, (key,))


def run_stage(stage, args, references, prices, key, transport):
    method, url = BINDINGS[stage]
    record = dict(time_utc=datetime.now(timezone.utc).isoformat(), stage=stage, http_status=None,
                  request_id=None, model=args.model, size=args.size, quality=args.quality,
                  input_images=[], output_images=[], image_count=0, usage=None, response_keys=[])
    headers = [("accept", "application/json"), ("authorization", "Bearer " + key)]
    body = b""
    if stage in PROMPTS:
        fields = dict(model=args.model, size=args.size, quality=args.quality, n=1,
                      output_format="png", prompt=PROMPTS[stage])
        if stage == "edit":
            record["input_images"] = [png_metadata(image) for image in references]
            content_type, body = multipart(fields, references, args.image_field)
        else:
            content_type, body = "application/json", json.dumps(fields).encode()
        headers.append(("content-type", content_type))

    def receipt(status, response_headers):
        record.update(http_status=status, request_id=identifier(response_headers.get("x-request-id")))

    timeout = 120
    seal = SealedRequest("openai-image-probe", method, url, tuple(headers), body, timeout,
                         16 * MIB, Deadline(monotonic() + timeout))
    outgoing = ExactHttpRequest(seal, secrets=(key,), receipt=receipt,
                                error_statuses=tuple(range(300, 600)))
    images = []
    classification = "invalid_response"
    wire = b""
    try:
        wire = transport.send(outgoing)
        status = record["http_status"]
        if status is None:
            raise ValueError
        classification = "redirect" if 300 <= status < 400 else (
            "http_error" if not 200 <= status < 300 else "invalid_response")
        payload = json.loads(wire.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError
        record["response_keys"] = sorted(name for name in payload if identifier(name))
        usage = payload.get("usage")
        if isinstance(usage, dict) and numeric_usage(usage):
            record["usage"] = usage
        if prices is not None and stage in PROMPTS:
            record["price_table_version"] = prices[0]
            record["estimated_cost_usd"] = estimate(record["usage"], prices)
        if classification == "http_error":
            error = payload.get("error")
            if isinstance(error, dict):
                record["error"] = {name: identifier(error.get(name))
                                   for name in ("type", "code", "param")}
        if classification == "invalid_response":
            data = payload["data"]
            if not isinstance(data, list):
                raise ValueError
            if stage == "models":
                record.update(models=model_metadata(data), supported_operations="unverified",
                              supported_parameters="unverified")
            else:
                record["image_count"] = len(data)
                images, record["output_images"] = image_metadata(data, key)
                if len(images) != 1:
                    raise ValueError
            classification = "ok"
    except ProviderFailure as failure:
        if failure.status is not None:
            record["http_status"] = failure.status
        classification = ("timeout" if failure.code == ErrorCode.REQUEST_TIMEOUT
                          else "transport_failure")
    except TimeoutError:
        classification = "timeout"
    except OSError:
        classification = "transport_failure"
    except (TypeError, ValueError, KeyError, RecursionError, ArithmeticError):
        pass

    record["classification"] = classification
    try:
        checked(record, key, wire)
        visible = json.dumps(record, ensure_ascii=False)
        if any(prompt in visible for prompt in PROMPTS.values()):
            raise ValueError
    except (ProviderFailure, TypeError, ValueError, RecursionError):
        return {"time_utc": record["time_utc"], "stage": stage, "classification": "unsafe_response"}, []
    return record, images if classification == "ok" else []


def open_public(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_result(args, record, images):
    with os.fdopen(open_public(args.output, os.O_WRONLY | os.O_APPEND | os.O_CREAT),
                   "a", encoding="utf-8") as log:
        log.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
    if args.save_dir is not None and images:
        args.save_dir.mkdir(parents=True, exist_ok=True)
        for image in images:
            path = args.save_dir / f"{record['stage']}-{uuid4().hex}.png"
            with os.fdopen(open_public(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as output:
                output.write(image)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stages", default="models")
    for field in ("model", "size", "quality"):
        parser.add_argument("--" + field, type=identifier)
    parser.add_argument("--reference", action="append", type=Path, default=[])
    parser.add_argument("--image-field", choices=("image", "image[]"), default="image[]")
    parser.add_argument("--spend-ok", action="store_true")
    parser.add_argument("--max-images", type=int, choices=(1, 2))
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("~/openai-image-probe.jsonl"))
    parser.add_argument("--price-table", type=Path)
    parser.add_argument("--save-dir", type=Path)
    args = parser.parse_args(argv)
    args.output = args.output.expanduser()
    args.stages = args.stages.split(",")
    return args


def main(argv=None, *, transport=None):
    args = parse_args(argv)
    if any(stage not in BINDINGS for stage in args.stages):
        print("FAIL invalid_stages")
        return 2
    paid = sum(stage in PROMPTS for stage in args.stages)
    if paid and (not args.spend_ok or args.max_images is None or paid > args.max_images):
        print("FAIL spend_guard")
        return 2
    if paid and not all((args.model, args.size, args.quality)):
        print("FAIL missing_settings")
        return 2
    try:
        prices = load_prices(args.price_table)
        references = []
        if args.reference and ("edit" not in args.stages or len(args.reference) > 2):
            raise ValueError
        if "edit" in args.stages:
            for path in args.reference:
                with path.open("rb") as source:
                    image = source.read(8 * MIB + 1)
                references.append(image)
                if sum(map(len, references)) > 8 * MIB:
                    raise ValueError
                png_metadata(image)
            if not references:
                references.append(synthetic_png())
    except (OSError, TypeError, ValueError, KeyError, InvalidOperation, RecursionError):
        print("FAIL invalid_input")
        return 2
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            key = getpass("OpenAI API key: ")
    except (GetPassWarning, OSError, EOFError, KeyboardInterrupt):
        print("FAIL credential_unavailable")
        return 2
    if not key or len(key) > RESPONSE_SECRET_MAX or not all(33 <= ord(char) <= 126 for char in key):
        print("FAIL credential_invalid")
        return 2
    try:
        checked({"output": str(args.output), "model": args.model, "size": args.size,
                 "quality": args.quality}, key)
    except (ProviderFailure, ValueError):
        print("FAIL unsafe_input")
        return 2
    if transport is None:
        transport = UrllibTransport()
    for stage in args.stages:
        if stage in PROMPTS and not args.yes:
            try:
                input(f"{stage} {args.model} {args.size} {args.quality} 1 image. Press Enter: ")
            except (EOFError, KeyboardInterrupt):
                print(stage, "FAIL cancelled")
                return 1
        record, images = run_stage(stage, args, references, prices, key, transport)
        try:
            write_result(args, record, images)
        except (OSError, ValueError):
            print(stage, "FAIL output_error", args.output)
            return 1
        classification = record["classification"]
        print(stage, "PASS" if classification == "ok" else "FAIL", classification, args.output)
        if classification != "ok":
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
