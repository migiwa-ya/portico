from copy import deepcopy
from hashlib import sha256
import json
from unittest import TestCase

from setup.common.shapes import SHAPES
from setup.linux import settings as linux_template, verify_review as linux_review
from setup.mac import settings as mac_template, verify_review as mac_review
from setup.mac.tests import test_lane_deployment as mac_fixture

from lanes.registration import configured_snapshot, source_snapshot


class DeploymentTests(TestCase):
    def test_mac_review_binds_parameters_and_egress(self):
        settings = mac_fixture.LaneDeploymentTests().arguments()
        del settings["snapshot"]
        settings["accounts"]["github-repo-ops"] = mac_template.template({})["accounts"]["github-repo-ops"]
        self.check_review(settings, mac_review.approved_files, "release/")

    def test_linux_review_provisions_pending_lane_and_uses_approved_activation(self):
        settings = linux_template.template(enabled_only=True)
        template = linux_template.template()
        settings["presets"]["github"] = template["presets"]["github"]
        settings["accounts"]["github-repo-ops"] = template["accounts"]["github-repo-ops"]
        github_hosts = ("api.github.com:443", "github.com:443")
        settings["lane_addresses"].update({host: template["lane_addresses"][host] for host in github_hosts})
        pending = linux_review.approved_files(settings)
        self.assertNotIn("github-repo-ops", json.loads(pending["enabled-lanes.json"][1]))
        files = self.check_review(settings, linux_review.approved_files, "")
        self.assertIn("github-repo-ops", json.loads(files["enabled-lanes.json"][1]))
        uid = settings["accounts"]["github-repo-ops"]["uid"]
        rules = files["portico.nft"][1].decode()
        for host in github_hosts:
            addresses = settings["lane_addresses"][host]
            self.assertIn(f'meta skuid {uid} ip daddr {{ {addresses[0]} }} tcp dport 443 accept comment "{host}"', rules)
        self.assertNotIn(f"meta skuid {uid} tcp dport 443 accept", rules)
        del settings["lane_addresses"]["github.com:443"]
        with self.assertRaisesRegex(ValueError, "lane addresses"):
            linux_review.approved_files(settings)

    def check_review(self, settings, review, prefix):
        settings = deepcopy(settings)
        account = settings["accounts"]["github-repo-ops"]
        account["prefix"] = "fixture-"
        seat = account["seats"]["github-repo-ops"]
        seat.update(state="enabled", parameters={"repositories": ["example/repo"], "branch_prefixes": ["work/"]})
        settings["limits"]["operations"] = {"github.git.upload_pack": {"response_limit": 1234}}
        files = review(settings)
        name = prefix + "lane-runtime.json"
        runtime = json.loads(files[name][1])
        self.assertEqual(runtime["github-repo-ops"]["egress"], ["api.github.com:443", "github.com:443"])
        self.assertEqual(runtime["github-repo-ops"]["seats"]["github-repo-ops"], seat)
        self.assertEqual(runtime["github-repo-ops"]["operation_limits"], settings["limits"]["operations"])
        self.assertIn("github-repo-ops", configured_snapshot(source_snapshot(), runtime).enabled)
        row, = [row for row in json.loads(files[prefix + "lane-bindings.json"][1]) if row["lane"] == "github-repo-ops"]
        self.assertEqual(row["binding"], account["binding"])
        if prefix:
            self.assertEqual(row["credential_shape"], SHAPES[None])
        else:
            self.assertEqual(row["shape"], "op")
        approved = sha256(files[name][1]).digest()
        seat["parameters"]["repositories"] = ["example/other"]
        self.assertNotEqual(sha256(review(settings)[name][1]).digest(), approved)
        seat["parameters"]["repositories"] = ["bad"]
        with self.assertRaises(ValueError):
            review(settings)
        del account["seats"]
        with self.assertRaises(ValueError):
            review(settings)
        return files
