from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase

from portico.chat import DEFAULT_CHAT_BODY_LIMIT, MAX_CHAT_BODY_LIMIT
from setup.common.lane_deployment import deployment_inputs
from runtime.common.limits import DEFAULT_LIMITS, chat_body_limit
from adapters.file import template_ref
from setup.common.settings import template_accounts


class DeploymentInputsTests(TestCase):
    def arguments(self):
        preset = SimpleNamespace(id="fixture-lane", shape="chat", driver="fixture-driver", binding="fixed")
        seat = SimpleNamespace(preset=preset, state="enabled", shape="chat")
        snapshot = SimpleNamespace(enabled={"seat": seat}, seats={"seat": seat},
                                   bindings={"fixed": SimpleNamespace(egress="fixture.invalid")})
        accounts = template_accounts(snapshot, identity=lambda lane, i: (1200 + i, "service" + str(i)), template_ref=template_ref)
        accounts[preset.id]["binding"] = dict(kind="file", name=preset.id)
        accounts[preset.id]["prefix"] = "fixture."
        return dict(accounts=accounts, caller_uid=1000, caller_gid=1000,
                    bridge_user="bridge", bridge_uid=1100, snapshot=snapshot,
                    limits=dict(DEFAULT_LIMITS), interpreter="/fixture/python",
                    account_name_pattern=r"[a-z]+")

    def test_platform_inputs_select_identities_and_runtime_without_platform_defaults(self):
        args = self.arguments()
        runtime, bindings = deployment_inputs(**args)
        account = args["accounts"]["fixture-lane"]
        self.assertEqual(runtime, {"fixture-lane": dict(DEFAULT_LIMITS, uid=1200, callers={"1000": {"seats": ["seat"]}},
                         interpreter="/fixture/python", bootstrap="secrets/fixture-lane",
                         credential_prefix="fixture.", egress="fixture.invalid")})
        self.assertEqual(bindings, [dict(lane="fixture-lane", uid=1200, binding=account["binding"],
                                        shape="chat", prefix="fixture.")])

    def test_seat_and_lane_id_limit(self):
        args = self.arguments()
        seats = args["snapshot"].seats
        seats["x" * 24] = seats.pop("seat")
        deployment_inputs(**args)
        seats["x" * 25] = seats.pop("x" * 24)
        with self.assertRaisesRegex(ValueError, "exceeds 24 characters"):
            deployment_inputs(**args)
        args = self.arguments()
        args["accounts"]["fixture-lane"]["seats"] = {"x" * 25: {}}
        with self.assertRaisesRegex(ValueError, "exceeds 24 characters"):
            deployment_inputs(**args)
        args = self.arguments()
        args["accounts"]["x" * 25] = args["accounts"].pop("fixture-lane")
        with self.assertRaisesRegex(ValueError, "exceeds 24 characters"):
            deployment_inputs(**args)

    def test_duplicate_identities_and_out_of_range_uids_are_rejected(self):
        for uid in (0, True, 2**32 - 1, 2**32, 1000, 1100):
            with self.subTest(uid=uid):
                args = self.arguments()
                args["accounts"]["fixture-lane"]["uid"] = uid
                with self.assertRaisesRegex(ValueError, "distinct identities"):
                    deployment_inputs(**args)
        for uid in (1, 2**32 - 2):
            args = self.arguments()
            args["accounts"]["fixture-lane"]["uid"] = uid
            self.assertEqual(deployment_inputs(**args)[0]["fixture-lane"]["uid"], uid)

    def test_reserved_caller_ids(self):
        for key in ("caller_uid", "caller_gid"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "invalid caller identity"):
                deployment_inputs(**{**self.arguments(), key: 2**32 - 1})

    def test_limits_keep_the_original_upper_boundary(self):
        for seconds in (0, True, 601):
            with self.subTest(seconds=seconds):
                args = self.arguments()
                args["limits"]["maximum_seconds"] = seconds
                with self.assertRaisesRegex(ValueError, "worker limits"):
                    deployment_inputs(**args)
        args = self.arguments()
        args["limits"]["maximum_seconds"] = 600
        self.assertEqual(deployment_inputs(**args)[0]["fixture-lane"]["maximum_seconds"], 600)

    def test_chat_body_limit_is_optional_and_bounded(self):
        args = self.arguments()
        self.assertEqual(args["limits"]["image_limit"], 4194304)
        del args["limits"]["body_limit"]
        entry = deployment_inputs(**args)[0]["fixture-lane"]
        self.assertNotIn("body_limit", entry)
        self.assertEqual(chat_body_limit(entry), DEFAULT_CHAT_BODY_LIMIT)
        for value in (1, 48 * 1024 * 1024, MAX_CHAT_BODY_LIMIT):
            with self.subTest(value=value):
                args["limits"]["body_limit"] = value
                self.assertEqual(deployment_inputs(**args)[0]["fixture-lane"]["body_limit"], value)
        for value in (-1, 0, MAX_CHAT_BODY_LIMIT + 1, True, "33554432", None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "limits.body_limit"):
                args["limits"]["body_limit"] = value
                deployment_inputs(**args)

    def test_pending_templates_preserve_order_and_enabled_only_filter(self):
        snapshot = self.arguments()["snapshot"]
        pending = deepcopy(snapshot.enabled["seat"])
        pending.state, pending.shape = "pending-verification", "chat"
        pending.preset.id, pending.preset.shape = "pending-lane", "chat"
        snapshot.seats["pending"] = pending
        options = dict(identity=lambda lane, i: (1200 + i, "service" + str(i)), template_ref=template_ref)
        rows = template_accounts(snapshot, **options)
        self.assertEqual(list(rows), ["fixture-lane", "pending-lane"])
        self.assertEqual(rows["pending-lane"]["uid"], 1201)
        self.assertEqual(rows["pending-lane"]["prefix"], "REPLACE")
        self.assertEqual(list(template_accounts(snapshot, **options, enabled_only=True)), ["fixture-lane"])
