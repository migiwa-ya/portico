from tests import require_presets
from copy import deepcopy
from hashlib import sha256
import json
import plistlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from lanes.registration import source_snapshot
from setup.mac import verify_review
from setup.mac.lane_deployment import render
from setup.mac.settings import template


PYTHON = {
    "version": "3.13.2", "sha256": "a" * 64, "team_id": "ABCDE12345",
    "executable": "/Library/Frameworks/Python.framework/Versions/3.13/Resources/Python.app/Contents/MacOS/Python",
}


class LaneDeploymentTests(TestCase):
    def arguments(self):
        snapshot = source_snapshot()
        lanes = template({}, enabled_only=True)["accounts"]
        accounts = {lane: {"uid": lanes[lane]["uid"], "user": f"_lane{index}", "prefix": "fixture-",
                           "binding": {"kind": "file", "name": lane}}
                    for index, lane in enumerate(lanes)}
        for lane, account in lanes.items():
            if "seats" in account:
                accounts[lane]["seats"] = account["seats"]
        from lanes.presets import current
        return dict(presets=json.loads(current().encoded), python=PYTHON.copy(), root="/Library/PorticoReview", label="local.portico.review", accounts=accounts,
                    caller_uid=501, caller_gid=502, bridge_user="_bridge", bridge_uid=429, snapshot=snapshot,
                    limits={"maximum_seconds": 60, "response_limit": 4096, "output_limit": 2048, "image_limit": 1024})

    def test_plists_and_binding_inputs_have_review_modes_and_hashes(self):
        args = self.arguments()
        files, manifest = render(**args)
        self.assertEqual((files, manifest), render(**args))
        for name, (mode, data) in files.items():
            self.assertEqual(manifest[name], {"mode": mode, "sha256": sha256(data).hexdigest()})
            if name in ("portico", "portico-gateway"):
                self.assertEqual(mode, 0o555)
            elif name == "lane-bindings.json":
                self.assertEqual(mode, 0o440)
            else:
                self.assertEqual(mode, 0o644 if name.endswith(".plist") else 0o444)
        bridge = plistlib.loads(files["local.portico.review.worker-bridge.plist"][1])
        self.assertEqual(bridge["UserName"], "_bridge")
        self.assertEqual(bridge["ProgramArguments"], ["/Library/PorticoReview/worker-bridge"])
        self.assertEqual(set(bridge["Sockets"]), {"WorkerControl", "WorkerKey"})
        self.assertEqual(bridge["Sockets"]["WorkerKey"]["SockPathName"],
                         "/Library/PorticoReview/run/keys/worker-key.sock")
        runtime = json.loads(files["lane-runtime.json"][1])
        bindings = json.loads(files["lane-bindings.json"][1])
        for row in bindings:
            account = args["accounts"][row["lane"]]
            self.assertEqual(row["binding"], account["binding"])
            self.assertEqual(runtime[row["lane"]]["uid"], account["uid"])

    def test_concurrency_is_rejected_for_other_lanes(self):
        require_presets("openai_compatible", "gemini")
        settings = template({}, enabled_only=True)
        settings["python"] = PYTHON
        next(iter(settings["accounts"].values()))["concurrency"] = 10
        with self.assertRaisesRegex(ValueError, "invalid account fields"):
            render(**settings, snapshot=source_snapshot())

    def test_rejects_a_lane_sharing_caller_identity(self):
        require_presets("openai_compatible", "gemini")
        args = self.arguments()
        next(iter(args["accounts"].values()))["uid"] = args["caller_uid"]
        with self.assertRaises(ValueError):
            render(**args)

def image_settings():
    from presets.openai_image.pricing import MODEL

    settings = LaneDeploymentTests().arguments()
    del settings["snapshot"]
    openai_api = template({})["accounts"]["openai-api"]
    openai_api.update(uid=436, user="_portico_openai_api")
    settings["accounts"]["openai-api"] = openai_api
    settings["accounts"]["openai-image"] = {
        "uid": 440, "user": "_portico_openai_image", "binding": dict(openai_api["binding"]), "prefix": openai_api["prefix"],
        "seats": {"openai-image": {"state": "pending-verification", "parameters": {"max_n": 1}}},
        "image_budget": {
            "daily_images": 30, "daily_usd": "5.00", "timezone": "Asia/Tokyo",
            "pricing": {
                "model": MODEL, "version": "fixture",
                "usd_per_million_tokens": {"text_input": "1", "image_input": "1", "image_output": "1"},
                "max_output_image_tokens": {"1024x1024": {"low": 10}},
                "max_reference_image_tokens": 100,
            },
        },
    }
    settings["limits"]["operations"] = {
        op: {"response_limit": 16777216, "output_limit": 16777216}
        for op in ("image.generate", "image.edit", "image.budget")
    }
    return settings


class ImageDeploymentTests(TestCase):
    def test_review_preserves_shared_item_and_separate_lane(self):
        require_presets("openai_compatible", "openai_image")
        settings = image_settings()
        account = settings["accounts"]["openai-image"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "bridge"
            binary.write_bytes(b"synthetic bridge")
            stage = root / "stage"
            approval = verify_review.build(settings, binary, stage)
            manifest, files = verify_review.bundle(stage, approval)

        self.assertEqual(manifest["directories"]["state/sessions/openai-image"],
                         {"uid": 440, "gid": 440, "mode": 0o700})
        runtime = json.loads(files["release/lane-runtime.json"][1])["openai-image"]
        self.assertEqual(runtime["image_budget"], account["image_budget"])
        self.assertEqual(runtime["seats"], account["seats"])
        self.assertEqual(runtime["operation_limits"], settings["limits"]["operations"])
        self.assertEqual(runtime["egress"], "api.openai.com:443")
        bindings = {row["lane"]: row for row in json.loads(files["release/lane-bindings.json"][1])}
        self.assertEqual(bindings["openai-image"]["binding"], bindings["openai-api"]["binding"])
        self.assertNotEqual(bindings["openai-image"]["uid"], bindings["openai-api"]["uid"])
        job = f'jobs/{settings["label"]}.openai-image'
        plist = plistlib.loads(files[job + ".plist"][1])
        self.assertEqual(plist["UserName"], account["user"])
        self.assertEqual(plist["Sockets"]["Requests"]["SockPathName"], settings["root"] + "/run/openai-image.sock")
        self.assertNotIn(job + ".sweep.plist", files)

    def test_rejects_missing_and_invalid_image_components(self):
        require_presets("openai_compatible", "openai_image")
        base = image_settings()
        cases = (
            (("accounts", "openai-image", "uid"), 0),
            (("accounts", "openai-image", "user"), "bad/name"),
            (("accounts", "openai-image", "binding", "name"), "../invalid"),
            (("accounts", "openai-image", "image_budget"), None),
            (("accounts", "openai-image", "image_budget", "pricing"), {}),
            (("accounts", "openai-image", "seats", "openai-image", "state"), None),
            (("accounts", "openai-image", "seats", "openai-image", "parameters", "max_n"), None),
            (("limits", "operations", "image.edit"), None),
            (("limits", "operations", "image.generate", "output_limit"), 1024),
        )
        for path, value in cases:
            with self.subTest(path=path):
                settings = deepcopy(base)
                row = settings
                for key in path[:-1]:
                    row = row[key]
                if value is None:
                    del row[path[-1]]
                else:
                    row[path[-1]] = value
                with self.assertRaises(ValueError):
                    verify_review.approved_files(settings)


class CredentialPrefixTests(TestCase):
    def test_dotted_prefix_is_accepted_and_other_punctuation_is_not(self):
        require_presets("openai_compatible", "gemini")
        base = LaneDeploymentTests().arguments()
        lane = next(name for name, account in base["accounts"].items() if "prefix" in account)
        for prefix, accepted in (("AQ.Ab8", True), ("oc_sk_x1y", True), ("bad/prefix", False), ("a b", False)):
            args = LaneDeploymentTests().arguments()
            args["accounts"][lane]["prefix"] = prefix
            with self.subTest(prefix=prefix):
                if accepted:
                    render(**args)
                else:
                    with self.assertRaises(ValueError):
                        render(**args)
