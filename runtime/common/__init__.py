"""Platform-independent deployment and dedicated-lane runtime support."""

CREDENTIAL_CHARACTERS = r"[A-Za-z0-9._-]"
CREDENTIAL_PATTERN = CREDENTIAL_CHARACTERS + "+"
CREDENTIAL_PREFIX_PATTERN = CREDENTIAL_CHARACTERS + "{3,32}"

MAX_SUBSCRIPTION_CONCURRENCY = 16


def simple_credential(row, *, sessions=False):
    # Session settings are only present in the runtime, never in the binding.
    return row["shape"] in ("chat", "op") and "credential_format" not in row and not sessions


def subscription_concurrency(value):
    if type(value) is not int or not 1 <= value <= MAX_SUBSCRIPTION_CONCURRENCY:
        raise ValueError(f"subscription concurrency must be an integer from 1 to {MAX_SUBSCRIPTION_CONCURRENCY}")
    return value
