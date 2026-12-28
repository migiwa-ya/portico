"""Account, credential, fixed egress and retained ledger policies."""

from lanes.hooks import DeployHooks, TemplateArgument
from portico.callers import caller_seats
from .codec import OUTPUT_LIMIT
from .pricing import BUDGET, EDIT, GENERATE, LANE, MODEL, load_image_budget


OPENAI_API_LANE = "openai-api"


def image_operation_limits():
    return {op: {"response_limit": OUTPUT_LIMIT, "output_limit": OUTPUT_LIMIT}
            for op in (GENERATE, EDIT, BUDGET)}


def runtime_fields(account):
    load_image_budget(account["image_budget"])
    return {"image_budget": account["image_budget"]}


def fixed_item(source):
    import adapters
    return getattr(adapters.by_kind(source), "fixed_item", False) is True


def validate_sources(platform, accounts):
    if platform != "linux":
        return
    if not fixed_item(accounts[LANE]["binding"]["kind"]):
        raise ValueError("OpenAI image requires its fixed source")


def validate_runtime(account, runtime):
    if "max_n" not in account["seats"][LANE]["parameters"]:
        raise ValueError("missing OpenAI image max_n")
    if runtime.get("operation_limits") != image_operation_limits():
        raise ValueError("OpenAI image operations require 16 MiB response and output limits")


def linux_template(result, snapshot, options, source):
    if not fixed_item(source):
        raise ValueError(f"OpenAI image does not support --source {source}")
    add_image(result, snapshot, options["identity"], options["template_ref"], result["accounts"].get(OPENAI_API_LANE))
    seat = snapshot.seats[LANE]
    result["lane_addresses"][snapshot.bindings[seat.preset.binding].egress] = ["192.0.2.39"]


def add_image(result, snapshot, identity, template_ref, openai_api=None):
    accounts = result["accounts"]
    uid, user = identity(LANE, len(accounts))
    seat = snapshot.seats[LANE]
    accounts[LANE] = {
        "uid": uid, "user": user,
        "binding": dict(openai_api["binding"]) if openai_api else template_ref(LANE, None),
        "prefix": openai_api["prefix"] if openai_api else "REPLACE",
        "seats": {LANE: {"state": seat.state, "parameters": dict(seat.preset.parameters_template)}},
        "image_budget": {
            "daily_images": 100, "daily_usd": "5.00", "timezone": "UTC",
            "pricing": {
                "model": MODEL, "version": "ref-2026-12-10b",
                "usd_per_million_tokens": {"text_input": None, "image_input": None, "image_output": None},
                "max_output_image_tokens": {"1024x1024": {"low": None}},
                "max_reference_image_tokens": None,
            },
        },
    }
    result["limits"]["operations"] = image_operation_limits()


def postinstall(row, uid, *, run, query, scratch):
    def budget():
        result = query({"operation": BUDGET, "model": LANE, "input": {}})
        return (isinstance(result, dict) and result.get("operation") == BUDGET
                and result.get("model") == LANE and isinstance(result.get("result"), dict)
                and isinstance(result["result"].get("budget"), dict))

    run(f"scratch-metadata/{LANE}", lambda: scratch(LANE))
    if LANE in caller_seats(row, uid) and row["seats"][LANE]["state"] == "enabled":
        run(f"{BUDGET}/{LANE}", budget)


HOOKS = DeployHooks(
    arguments=(TemplateArgument("--with-openai-image", 8, "include the GPT Image deployment template", (LANE,)),),
    account_fields=("image_budget",), runtime_fields=runtime_fields, validate_sources=validate_sources,
    validate_runtime=validate_runtime, retain_ledger=True, scoped_egress=True,
    mac_template=add_image, linux_template=linux_template, postinstall=postinstall,
    mac_reasons=("OpenAI image operations require 16 MiB response and output limits",
                 "missing OpenAI image max_n"),
)
