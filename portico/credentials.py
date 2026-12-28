"""Detect a known credential in text before releasing a completed result."""

from base64 import b64encode, urlsafe_b64encode
import json
import re
from unicodedata import normalize
from urllib.parse import quote, quote_plus, unquote, unquote_plus


RESPONSE_SECRET_MAX = 4096

_PERCENT_ESCAPES = re.compile(r"(?:%[0-9a-fA-F]{2})+")
_JSON_ESCAPES = re.compile(r'(?:\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt]))+')


def _decode_json_escapes(text):
    def decode(match):
        escaped = match.group()
        decoded = json.loads('"' + escaped + '"')
        # Lone surrogate escapes are legal JSON but have no UTF-8 encoding.
        return decoded if all(not 0xD800 <= ord(char) <= 0xDFFF for char in decoded) else escaped

    return _JSON_ESCAPES.sub(decode, text)


def contains_credential(text: str, credential: str, *, normalize_unicode=False) -> bool:
    return contains_any_credential(text, (credential,), normalize_unicode=normalize_unicode)


def contains_any_credential(text: str, secrets, *, normalize_unicode=False) -> bool:
    """Search all known credentials at each stage of decoding."""
    encoded = set()
    byte_patterns = set()
    for credential in secrets:
        if not credential:
            continue
        if isinstance(credential, bytes):
            encoded.update((credential.decode("latin-1"), quote(credential, safe="")))
            byte_patterns.update((credential, b64encode(credential).rstrip(b"="),
                                  urlsafe_b64encode(credential).rstrip(b"=")))
            continue
        encoded.update((json.dumps(credential, ensure_ascii=True)[1:-1],
                        json.dumps(credential, ensure_ascii=False)[1:-1],
                        quote(credential, safe=""), quote_plus(credential, safe="")))
        for encoding in ("utf-8", "utf-16-le"):
            raw = credential.encode(encoding)
            byte_patterns.update((raw, b64encode(raw).rstrip(b"="),
                                  urlsafe_b64encode(raw).rstrip(b"=")))
    if not encoded:
        return False

    def matches(candidate):
        if any(value in candidate for value in encoded):
            return True
        visible = candidate.encode("utf-8")
        return any(value in visible for value in byte_patterns)

    for _ in range(9):
        if matches(text):
            return True
        if normalize_unicode:
            normalized = normalize("NFKC", text)
            if normalized != text and matches(normalized):
                return True
        decoded = _decode_url_escapes(text)
        if "\\" in decoded:
            decoded = _decode_json_escapes(decoded)
        if decoded == text:
            return False
        text = decoded
    return False


def _decode_url_escapes(text):
    if text.isascii():
        return unquote_plus(text)
    # Only adjacent %HH bytes can form a UTF-8 sequence. Leave literal
    # Unicode in place instead of splitting the input into ASCII stretches.
    return _PERCENT_ESCAPES.sub(lambda match: unquote(match.group()), text.replace("+", " "))


def contains_binary_credential(body: bytes, credential: str) -> bool:
    """Search binary responses in place for the credential and its known encodings."""
    variants = (credential,) if isinstance(credential, bytes) else tuple(
        credential.encode(encoding) for encoding in ("utf-8", "utf-16-le"))
    for raw in variants:
        if raw in body or any(encode(raw).rstrip(b"=") in body for encode in (b64encode, urlsafe_b64encode)):
            return True
        # Search Base64 embedded in a larger encoded value, at any alignment.
        # Whole encoded groups are independent of the adjoining bytes.
        for offset in range(3):
            interior = raw[offset:offset + (len(raw) - offset) // 3 * 3]
            if len(interior) >= 12 and any(encode(interior) in body for encode in (b64encode, urlsafe_b64encode)):
                return True
    if isinstance(credential, bytes):
        return quote(credential, safe="").encode("ascii") in body
    escaped = (quote(credential, safe=""), quote_plus(credential, safe=""),
               "".join(f"%{byte:02X}" for byte in credential.encode("utf-8")),
               "".join(f"\\u{ord(char):04x}" for char in credential))
    return any(value.encode("utf-8") in body for value in (*escaped, escaped[2].lower()))


OAUTH_FORMAT = "oauth-refresh"
OAUTH_MAXIMUM = 1024


def oauth_shape(patterns):
    return {
        "type": "json", "max": OAUTH_MAXIMUM, "trim": True, "reserved": True, "raw": r"[ -~]+",
        "fields": {"v": {"integer": 1}, **{k: {"pattern": v} for k, v in patterns.items()}},
    }
