"""Bounded transfer operations using the runtime's Jupyter proxy."""

from base64 import b64decode, b64encode
from hashlib import sha256
import re
from urllib.parse import quote

from lanes.api.worker_http import ResponseFailure
from portico.contracts import ErrorCode, ProviderFailure
from portico.credentials import RESPONSE_SECRET_MAX
from portico.operation import OperationResult, object_bytes
from portico.public import read_json

from .jobs import KERNEL_COMMON, helper
from .mcp import ToolFailure

BLOCK = 1024 * 1024
DOWNLOAD_BLOCK = 8 * BLOCK
UPLOAD_MAX = 256 * BLOCK
DOWNLOAD_MAX = 1024 * BLOCK
# ASCII secrets can use six bytes per JSON escape, each then percent-encoded
# with three bytes. This also covers Base64 of UTF-16-LE plus alignment.
RANGE_OVERLAP = 6 * 3 * RESPONSE_SECRET_MAX
DOWNLOAD_RESPONSE_LIMIT = DOWNLOAD_BLOCK + 2 * RANGE_OVERLAP
CONTENT_RANGE = re.compile(r"bytes (0|[1-9][0-9]{0,9})-(0|[1-9][0-9]{0,9})/(0|[1-9][0-9]{0,9})")
UNSATISFIABLE = re.compile(r"bytes \*/(0|[1-9][0-9]{0,9})")

# A fixed-size header records progress and chains each chunk to its predecessor.
# Each PUT replaces one staging file, so replay cannot append bytes.
HEADER_BYTES = 512
UPLOAD_BLOCK = 8 * BLOCK

UPLOAD = KERNEL_COMMON + """
from hashlib import sha256

def run(data):
    root = Path('/content/.portico/uploads')
    directory = root / data['id']
    invalid = {'error': 'invalid_state'}
    try:
        target = public_file(data['path'])
    except ValueError:
        return invalid
    if (root.is_symlink() or root.parent.is_symlink() or directory.is_symlink()
            or (root / (data['id'] + '.json')).exists()
            or (directory / 'complete').exists()):
        return invalid
    if data['phase'] == 'prepare':
        root.mkdir(parents=True, exist_ok=True)
        directory.mkdir(exist_ok=True)
        first = directory / 'first'
        if first.exists():
            if first.is_symlink() or first.read_text() != data['header']:
                return invalid
        else:
            write_atomic(first, data['header'])
        return {'prepared': True, 'staged': (directory / '1.block').exists()}
    if not target.parent.is_dir():
        return invalid
    size = 0
    previous = ''
    assembled = directory / 'assembled'
    if not (directory / 'first').is_file() or assembled.is_symlink():
        return invalid
    with assembled.open('wb') as output:
        for index in range(1, data['index'] + 1):
            part = directory / (str(index) + '.block')
            if not part.is_file() or part.is_symlink():
                return invalid
            with part.open('rb') as stream:
                header = stream.read(512)
                block = stream.read(8 * 1024 * 1024 + 1)
            if len(header) != 512 or len(block) > 8 * 1024 * 1024:
                return invalid
            try:
                header_text = header.decode('ascii')
                row = json.loads(header_text)
            except ValueError:
                return invalid
            if index == 1 and header_text != (directory / 'first').read_text():
                return invalid
            if index == data['index'] and header_text != data['header']:
                return invalid
            size += len(block)
            expected = {'path_hash': data['path_hash'], 'previous': previous,
                        'index': index, 'size': len(block), 'total': size,
                        'digest': sha256(block).hexdigest(), 'final': index == data['index']}
            if row != expected or size > 256 * 1024 * 1024:
                return invalid
            previous = sha256(header).hexdigest()
            output.write(block)
    os.replace(assembled, target)
    write_atomic(directory / 'complete', str(size))
    for index in range(1, data['index'] + 1):
        (directory / (str(index) + '.block')).unlink()
    return {'next_index': data['index'] + 1, 'bytes_received': size, 'complete': True}
"""


def read_header(mcp, origin, path, index, path_hash, *, verify=False):
    def decode(body, total):
        header, block = body[:HEADER_BYTES], body[HEADER_BYTES:]
        try:
            row = read_json(header)
        except ValueError:
            raise ProviderFailure(ErrorCode.INVALID_STATE) from None
        if (type(row) is not dict or row.keys() != {
                "path_hash", "previous", "index", "size", "total", "digest", "final"}
                or row["path_hash"] != path_hash or type(row["index"]) is not int or row["index"] != index
                or type(row["size"]) is not int or not 0 <= row["size"] <= UPLOAD_BLOCK
                or len(header) != HEADER_BYTES or total != HEADER_BYTES + row["size"]
                or type(row["total"]) is not int or not row["size"] <= row["total"] <= UPLOAD_MAX
                or type(row["final"]) is not bool):
            raise ProviderFailure(ErrorCode.INVALID_STATE)
        if verify and (len(block) != row["size"] or sha256(block).hexdigest() != row["digest"]):
            raise ProviderFailure(ErrorCode.INVALID_STATE)
        return {"header_hash": sha256(header).hexdigest(), "total": row["total"], "final": row["final"]}

    return read_range(mcp, origin, path, 0, HEADER_BYTES + (UPLOAD_BLOCK if verify else 0),
                      HEADER_BYTES + UPLOAD_BLOCK, decode, stage="upload_header", missing=True)


def upload(mcp, get_kernel, name, inputs, transfer_id):
    raw = b64decode(inputs["data_base64"], validate=True)
    index, final, target = (inputs[field] for field in ("index", "final", "path"))
    path_hash = sha256(target.encode()).hexdigest()
    directory = "content/.portico/uploads/" + transfer_id
    path = f"{directory}/{index}.block"
    origin = mcp.connection(name)
    total, previous = len(raw), ""
    if index != 1:
        prior = read_header(mcp, origin, f"{directory}/{index - 1}.block", index - 1, path_hash, verify=True)
        if prior is None or prior["final"]:
            raise ProviderFailure(ErrorCode.INVALID_STATE)
        total += prior["total"]
        previous = prior["header_hash"]
    if total > UPLOAD_MAX:
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    header = object_bytes({"path_hash": path_hash, "previous": previous, "index": index,
                           "size": len(raw), "total": total, "digest": sha256(raw).hexdigest(),
                           "final": final}).ljust(HEADER_BYTES, b" ")
    data = {"id": transfer_id, "index": index, "path": target, "path_hash": path_hash,
            "header": header.decode("ascii")}
    if index == 1:
        prepared = helper(get_kernel(), UPLOAD, {**data, "phase": "prepare"})
        if (prepared.keys() != {"prepared", "staged"} or prepared["prepared"] is not True
                or type(prepared["staged"]) is not bool):
            raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "unexpected_result")
        staged = prepared["staged"]
    else:
        staged = True

    existing = read_header(mcp, origin, path, index, path_hash) if staged else None
    if existing is not None and existing["header_hash"] != sha256(header).hexdigest():
        raise ProviderFailure(ErrorCode.INVALID_STATE)
    if existing is None:
        receipt = mcp.new_receipt("proxy_upload")

        def written(body):
            if receipt.status == 429:
                raise ToolFailure(body.decode("utf-8", errors="replace"), 429)
            if not 200 <= receipt.status < 300:
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, receipt.status)
            return OperationResult({}, {})

        body = object_bytes({"type": "file", "format": "base64",
                             "content": b64encode(header + raw).decode("ascii")})
        try:
            mcp.retry(receipt, lambda: mcp.auth.exchange_origin(
                origin, "PUT", written, mutation=True, receipt=receipt, error_statuses=(429,),
                path_suffix="api/contents/" + path, body=body,
                headers=(("content-type", "application/json"),),
            ))
        except ProviderFailure as failure:
            if failure.status in (500, 502, 503, 504):
                raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN) from failure
            raise
    if final:
        return helper(get_kernel(), UPLOAD, {**data, "phase": "commit"}, mutation=True)

    def verify(body, size):
        if size != HEADER_BYTES + len(raw) or body[:HEADER_BYTES] != header or body[HEADER_BYTES:] != raw:
            raise ProviderFailure(ErrorCode.INVALID_STATE)
        return {}

    read_range(mcp, origin, path, 0, HEADER_BYTES + len(raw), HEADER_BYTES + UPLOAD_BLOCK,
               verify, stage="upload_verify")
    return {"next_index": index + 1, "bytes_received": total, "complete": False}


def download(mcp, name, inputs):
    offset, length = inputs["offset"], inputs["length"]

    def project(body, total):
        return {"data_base64": b64encode(body).decode("ascii"), "next_offset": offset + len(body),
                "total_bytes": total, "eof": offset + len(body) >= total}

    return read_range(mcp, mcp.connection(name), inputs["path"], offset, length,
                      DOWNLOAD_MAX, project, stage="proxy_download", overlap=True)


def read_range(mcp, origin, path, offset, length, maximum, project, *, stage, missing=False, overlap=False):
    path = "/".join(quote(part, safe="") for part in path.split("/"))
    receipt = mcp.new_receipt(stage)
    margin = RANGE_OVERLAP if overlap else 0
    fetch_start = max(0, offset - margin)
    fetch_end = offset + length + margin
    public_start = offset - fetch_start

    def decode(body):
        if receipt.status == 404:
            raise ProviderFailure(ErrorCode.NOT_FOUND_OR_FORBIDDEN, 404)
        if receipt.status == 429:
            raise ToolFailure(body.decode("utf-8", errors="replace"), 429)
        encoding = receipt.header("Content-Encoding")
        if encoding is not None and encoding.lower() != "identity":
            raise ValueError("unexpected response encoding")
        header = receipt.header("Content-Range")
        range_match = CONTENT_RANGE.fullmatch(header or "")
        eof_match = UNSATISFIABLE.fullmatch(header or "")
        if receipt.status == 200 and fetch_start == 0 and header is None:
            total = len(body)
            content_length = receipt.header("Content-Length")
            if total > fetch_end - fetch_start or (
                content_length is not None and not re.fullmatch(f"0*{total}", content_length)
            ):
                raise ValueError("unexpected full response length")
        elif receipt.status == 206 and range_match:
            start, end, total = map(int, range_match.groups())
            if (start != fetch_start or start > end or end != min(fetch_end, total) - 1
                    or len(body) != end - start + 1):
                raise ValueError("unexpected byte range")
        elif receipt.status == 416 and eof_match:
            total = int(eof_match[1])
            if fetch_start < total:
                raise ValueError("unexpected EOF")
            body = b""
        else:
            raise ValueError("byte ranges required")
        if total > maximum:
            raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
        return OperationResult(project(body[public_start:public_start + length], total), {})

    try:
        return mcp.retry(receipt, lambda: mcp.auth.exchange_origin(
            origin, "GET", decode, path_suffix="files/" + path, receipt=receipt, error_statuses=(404, 416, 429),
            headers=(("range", f"bytes={fetch_start}-{fetch_end - 1}"), ("accept-encoding", "identity")),
            inspect_binary_text=overlap,
        )).result
    except ProviderFailure as failure:
        if failure.status == 404:
            if missing:
                return None
            raise ProviderFailure(ErrorCode.NOT_FOUND_OR_FORBIDDEN) from None
        raise
