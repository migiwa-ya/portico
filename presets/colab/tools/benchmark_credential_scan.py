"""Time a download boundary scan. Run from the repo with -m presets.colab.tools.benchmark_credential_scan."""

from pathlib import Path
import sys
from random import Random
from time import perf_counter

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from presets.colab.files import RANGE_OVERLAP
from lanes.api.worker_http import contains_encoded_credential
from portico import credentials


def main():
    body = Random(0).randbytes(8 * 1024 * 1024 + 2 * RANGE_OVERLAP)
    secrets = ("A1" * 1024, "B2" * 32, "C3" * 52)

    start = perf_counter()
    text = body.decode("utf-8", errors="replace")
    if hasattr(credentials, "contains_any_credential"):
        found = credentials.contains_any_credential(text, secrets, normalize_unicode=True)
    else:
        found = any(credentials.contains_credential(text, secret, normalize_unicode=True)
                    for secret in secrets)
    found = found or any(contains_encoded_credential(text, secret, clipped=True) for secret in secrets)
    found = found or any(credentials.contains_binary_credential(body, secret) for secret in secrets)
    elapsed = perf_counter() - start
    assert not found
    print(f"{len(body):,} bytes, {len(secrets)} credentials: {elapsed:.3f} s")


if __name__ == "__main__":
    main()
