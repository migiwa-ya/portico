"""Daemon-owned accounting and worker isolation."""

from lanes.hooks import RuntimeHooks
from lanes.registration import runtime_extension
from portico.contracts import ErrorCode, ProviderFailure


def completion(base, runtime, *, observe):
    if base is None or runtime is None:
        class Unavailable:
            def complete(self, *args):
                raise ProviderFailure(ErrorCode.BUDGET_LEDGER_UNAVAILABLE)

        return Unavailable()
    from .image_budget import ImageBudgetService

    return ImageBudgetService(base, runtime, observe=observe)


def validate_target(snapshot, preset, inputs):
    budget = runtime_extension(snapshot, preset)
    if budget is None:
        raise ProviderFailure(ErrorCode.BUDGET_UNCONFIGURED)
    budget.reservation(inputs)


HOOKS = RuntimeHooks(completion=completion, validate_target=validate_target, restrict_reads=True)
