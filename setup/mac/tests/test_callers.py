from tests import require_presets

require_presets("colab", "github")

import json
import plistlib
from unittest import TestCase

from setup.linux.lane_deployment import caller_settings as linux_callers
from setup.mac.lane_deployment import render
from . import test_lane_deployment
from presets.colab.tests import test_mac_session_deployment as test_session_deployment


class MacCallerTests(TestCase):
    def setUp(self):
        self.args = test_lane_deployment.LaneDeploymentTests().arguments()
        self.first = {"uid": self.args.pop("caller_uid"), "gid": self.args.pop("caller_gid")}
        self.gateway = {"port": 18767, "home": "/Users/guest"}
        self.second = {"uid": 506, "gid": 506, "gateway": self.gateway}
        self.callers = {"first": self.first, "guest": self.second}
        self.args.update(callers=self.callers, caller_group="portico_callers", caller_group_gid=507)

    def test_shared_sockets_keep_session_owner(self):
        config = test_session_deployment.settings()
        self.args["accounts"] = config["accounts"]
        files, _ = render(**self.args)
        for lane, account in config["accounts"].items():
            job = plistlib.loads(files[f'{config["label"]}.{lane}.plist'][1])
            sock = job["Sockets"]["Requests"]
            self.assertEqual(sock["SockPathGroup"], 507)
            self.assertEqual(sock["SockPathOwner"], account["uid"] if "sessions" in account else 0)
            self.assertEqual(sock["SockPathMode"], 0o660)

    def test_gateway_validation(self):
        for gateway in (None, {}, dict(self.gateway, extra=True),
                        *(dict(self.gateway, port=p) for p in (True, 1023, 65536, "18767")),
                        *(dict(self.gateway, home=h) for h in (None, "Users/a", "/Users", "/Users/../a",
                                                              "/Users2/a", "/Users/" + "a" * 1024))):
            with self.subTest(gateway=gateway), self.assertRaisesRegex(ValueError, "gateway"):
                self.second["gateway"] = gateway
                render(**self.args)
        self.second["gateway"] = self.gateway
        self.first["gateway"] = dict(self.gateway, home="/Users/first")
        with self.assertRaisesRegex(ValueError, "duplicate gateway port"):
            render(**self.args)
        self.first["gateway"]["port"] = 1024
        self.gateway["port"] = 65535
        files, _ = render(**self.args)
        self.assertEqual(set(json.loads(files["gateway-settings.json"][1])["daemon_gateways"]), {"501", "506"})

    def test_github_scope_is_narrowed_for_guest(self):
        lane = "github-repo-ops"
        scope = {"repositories": ["Acme/One"], "branch_prefixes": ["guest/", "work/"],
                 "merge_checks": ["ci"], "allow_merge_check_bypass": True,
                 "allow_merge": True, "default_branch_push": True}
        self.args["accounts"][lane] = {
            "uid": 450, "user": "_github", "prefix": "fixture-",
            "binding": {"kind": "file", "name": "fixture-test-callers"},
            "seats": {lane: {"state": "enabled", "parameters": scope}},
        }
        narrower = {"branch_prefixes": ["guest/"], "allow_merge": False, "default_branch_push": False}
        narrower.update(merge_checks=["ci", "test"], allow_merge_check_bypass=False)
        self.second.update(seats=[lane], parameters={lane: narrower})
        files, _ = render(**self.args)
        row = json.loads(files["lane-runtime.json"][1])[lane]
        self.assertEqual(row["callers"]["506"]["parameters"][lane], {**scope, **narrower})
        self.assertEqual(row["seats"][lane]["parameters"], scope)

    def test_linux_rejects_mac_fields(self):
        for field in ({"gateway": self.gateway}, {"signing_runner_gid": 601}):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "invalid caller identity"):
                linux_callers({"callers": {"user": dict(self.first, **field)}})
