"""Control request budgets for the serial worker bridges."""

from time import monotonic, sleep

from portico.contracts import Deadline


def control_request(exchange, operation, assignment):
    if operation != b"R":
        exchange(Deadline(assignment.expires_at).remaining)
        return

    # Revoke is idempotent and must run even after the request expires.
    # Allow a queued claim to finish within its five-second resolution budget.
    expires = monotonic() + 30
    while True:
        attempt_expires = min(expires, monotonic() + 8)

        def remaining():
            seconds = attempt_expires - monotonic()
            if seconds <= 0:
                raise TimeoutError()
            return seconds

        try:
            exchange(remaining)
            return
        except OSError:
            delay = expires - monotonic()
            if delay <= 0:
                raise
            sleep(min(0.1, delay))
