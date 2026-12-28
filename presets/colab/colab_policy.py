"""Definition-bound dynamic origin policy."""

from dataclasses import dataclass

from lanes.presets import cached
from portico.managed import definition_json, dns_labels

LISTEN = ("127.0.0.1", 443)
CONFIG = "colab-egress.json"
CONNECT_FD, CONTROL_FD = "ColabConnect", "ColabControl"


def control_path(root):
    return root / "run" / "colab-egress.sock"


@dataclass(frozen=True)
class OriginPolicy:
    lane: str
    labels: int
    suffix: tuple
    file_operations: frozenset
    cpu_seat: str


@cached
def colab_policy(selection):
    row = next(row for row in selection.rows if row["driver"] == "colab")
    definition = definition_json(selection.resources[row["definition"]])
    policy = definition["dynamic_origin"]
    if policy["port"] != LISTEN[1] or type(policy["labels"]) is not int or policy["labels"] < 1:
        raise ValueError("invalid Colab origin policy")
    lane = definition["id"]
    uses = definition["sessions"]["uses"]
    operations = frozenset(uses[f"colab.{name}"] for name in ("upload", "download", "job.status"))
    cpu, = (seat["id"] for seat in definition["seats"] if seat["upstream_model"].split(".")[0] == "VARIANT_CPU")
    return OriginPolicy(lane, policy["labels"], tuple(dns_labels(policy["suffix"])), operations, cpu)
