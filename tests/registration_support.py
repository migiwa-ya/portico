import json

from lanes.registration import DRIVERS, read_source
from lanes.presets import ENABLED, Selection
from portico.managed import load_snapshot
from portico.public import json_bytes


# Match bundled fixtures even when the checkout also selects site presets.
DESCRIPTOR = Selection(json.loads(read_source(ENABLED)), checkout_defaults=True).registry
OTHER_CHAT = {row["definition"] for row in json.loads(DESCRIPTOR)["lanes"]
              if row["shape"] == "chat" and row["id"] != "opencode-go-api"}


def read_pending_go(name):
    data = read_source(name)
    if name != "presets/openai_compatible/lanes/opencode-go-api/definition.json":
        return data
    definition = json.loads(data)
    template = next(seat for seat in definition["seats"] if seat["id"] == "qwen4-max")
    definition["seats"].append(dict(
        template, id="synthetic-pending", upstream_model="synthetic-pending",
        state="pending-verification", capabilities=dict(template["capabilities"], tools=False),
    ))
    return json_bytes(definition)


def fixture_snapshot(*, go_only=False, source=read_source):
    def read(name):
        data = source(name)
        if go_only and name in OTHER_CHAT:
            # The Go-only HTTP harness has no routes for other chat lanes.
            definition = json.loads(data)
            for seat in definition["seats"]:
                seat["state"] = "pending-verification"
            return json.dumps(definition).encode()
        return data

    return load_snapshot(DESCRIPTOR, read, DRIVERS)
