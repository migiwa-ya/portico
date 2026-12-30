"""Check every five-step lease history against both bridges."""

from itertools import product
from pathlib import Path
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from lanes.presets import using
from portico.credential_shapes import API_KEY_SHAPE
from portico.worker_exchange import WorkerAssignment
from runtime.linux import bridge


EXPIRY = {"a": 2, "b": 3, "c": 4}
CAPACITIES = (1, 2)


def traces():
    # Three assignments can overfill both capacities. Five steps can fill two
    # slots, reach the first exact deadline, and register the third assignment.
    return product([*(action + name for action in "GKR" for name in EXPIRY), "T"], repeat=5)


def contract(trace, capacity, *, fault=None):
    """Each registration permits only one claim. Never grant a claim before
    registration, at or after expiry, or after revocation. Never exceed capacity.
    Claimed leases keep their slots until revoked or expired. Operations on one
    assignment leave the others unchanged.
    """
    deadlines = {name: expiry + 1 for name, expiry in EXPIRY.items()} if fault == "late expiry" else EXPIRY
    now = 0
    active = {}
    result = []
    for step in trace:
        if step == "T":
            now += 1
            active = {key: state for key, state in active.items() if now < deadlines[key]}
            result.append("-")
            continue
        action, name = step
        if action == "G":
            space = len(active) < capacity or fault == "unlimited"
            accepted = space and name not in active and now < deadlines[name]
            if accepted:
                active[name] = "unused"
        elif action == "K":
            accepted = active.get(name) == "unused"
            if accepted and fault != "reusable":
                active[name] = "claimed"
        elif action == "R":
            if fault != "ignore revoke":
                active.pop(name, None)
            accepted = True
        else:
            raise ValueError(step)
        result.append("1" if accepted else "0")
    return "".join(result)


class LeaseContractTests(TestCase):
    def test_rule_changes_are_observable(self):
        for fault in ("reusable", "late expiry", "unlimited", "ignore revoke"):
            with self.subTest(fault=fault):
                self.assertTrue(any(contract(trace, capacity) != contract(trace, capacity, fault=fault)
                                    for capacity in CAPACITIES for trace in traces()))

    def test_linux_admission(self):
        uid = 420
        row = dict(uid=uid, lane="fixture", shape="chat", prefix="demo-", cgroup="/fixture",
                   binding=dict(kind="file", name="fixture"), credential_shape=API_KEY_SHAPE)
        jobs = {name: WorkerAssignment("generation", name, "fixture", "driver", "chat.generate",
                                       "seat", expires, 1024, 1024, name)
                for name, expires in EXPIRY.items()}
        now = 0
        selected = self.enterContext(using({}))
        self.enterContext(patch.dict(selected.capacities))
        self.enterContext(patch.object(bridge, "monotonic", lambda: now))
        self.enterContext(patch.object(bridge, "record", lambda *args, **kwargs: None))
        for capacity in CAPACITIES:
            selected.capacities["fixture"] = capacity
            service = bridge.Bridge([row], None, None)
            for trace in traces():
                service.grants.clear()
                now = 0
                result = []
                for step in trace:
                    if step == "T":
                        now += 1
                        result.append("-")
                        continue
                    action, name = step
                    endpoint = "key" if action == "K" else "control"
                    try:
                        reply = service._admit(uid, endpoint, action.encode(), jobs[name])
                    except PermissionError:
                        result.append("0")
                    else:
                        expected = bridge.Claim(uid, None, EXPIRY[name]) if action == "K" else b"\x01"
                        self.assertEqual(reply, expected, (capacity, trace, step))
                        result.append("1")
                self.assertEqual("".join(result), contract(trace, capacity), (capacity, trace))

    @skipUnless(which("swiftc"), "requires swiftc")
    def test_mac_worker_grant(self):
        from runtime.mac.tests.swift import compile_sources

        mac = Path(__file__).resolve().parents[1] / "runtime/mac"
        with TemporaryDirectory() as directory:
            executable = Path(directory, "lease-checks")
            compile_sources(executable, [mac / "WorkerGrant.swift", mac / "tests/LeaseChecks.swift"])
            batch = "".join(f"{capacity} {' '.join(trace)}\n" for capacity in CAPACITIES for trace in traces())
            output = subprocess.run([executable, *map(str, EXPIRY.values())], input=batch,
                                    text=True, stdout=subprocess.PIPE, check=True, timeout=20)
        results = iter(output.stdout.splitlines())
        for capacity in CAPACITIES:
            for trace in traces():
                self.assertEqual(next(results, None), contract(trace, capacity), (capacity, trace))
        self.assertIsNone(next(results, None))
