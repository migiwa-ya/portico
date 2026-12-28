from tests import require_presets

require_presets("colab", "github", "openai_compatible")

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes.registration import source_snapshot
from portico.broker import Config
from portico.contracts import ErrorCode, ProviderFailure
from runtime.common.cli_entry import invoke
from runtime.common.lane_gateway import build_lane_service, gateway
from runtime.common import simple_credential
from setup.common.settings import deployment_callers
from setup.mac.lane_deployment import render
from presets.colab.tests.test_mac_session_deployment import settings


class CallerTests(TestCase):
    def setUp(self):
        self.settings = settings()
        self.snapshot = source_snapshot()
        self.first = {"uid": self.settings.pop("caller_uid"), "gid": self.settings.pop("caller_gid")}
        self.second = {"uid": 502, "gid": 20, "seats": ["colab-*", "qwen4-max"]}
        self.settings.update(caller_group="portico_callers", caller_group_gid=507)
        self.settings["callers"] = {"second": self.second, "first": self.first}

    def files(self):
        return render(**self.settings, snapshot=self.snapshot)[0]

    def runtime(self):
        return json.loads(self.files()["lane-runtime.json"][1])

    def test_privileged_requires_boolean_and_defaults_to_false(self):
        self.assertIs(deployment_callers(caller_uid=501, caller_gid=20)["default"]["privileged"], False)
        self.assertIs(deployment_callers(callers={"first": self.first})["first"]["privileged"], False)
        self.assertNotIn("privileged", self.first)
        for invalid in (None, 0, 1, 1.0, "true", "false", [], {}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "privileged"):
                deployment_callers(callers={"first": dict(self.first, privileged=invalid)})

    def test_mac_render_marks_only_existing_privileged_grants(self):
        expected = self.runtime()
        self.first["privileged"] = False
        self.second["privileged"] = True
        for row in expected.values():
            if "502" in row["callers"]:
                row["callers"]["502"]["privileged"] = True
        self.assertEqual(self.runtime(), expected)

    def github(self):
        lane = "github-repo-ops"
        scope = {"repositories": ["Acme/One", "acme/two"], "branch_prefixes": ["work/", "topic-"],
                 "merge_checks": ["ci"], "allow_merge_check_bypass": True,
                 "allow_merge": True, "allow_release_tag": True, "default_branch_push": True}
        self.settings["accounts"][lane] = {
            "uid": 447, "user": "_github", "prefix": "fixture-",
            "binding": {"kind": "file", "name": "fixture-test-callers"},
            "seats": {lane: {"state": "enabled", "parameters": scope}},
        }
        self.second["seats"] = ["github-*"]
        return lane, scope

    def test_simple_credential_excludes_special_lanes(self):
        for shape in ("passthrough", "sample-check", "sample-send", "sample-config"):
            self.assertFalse(simple_credential({"shape": shape, "prefix": "fixture-"}))
        for fmt in ("oauth-refresh", "fixture-special", "google-service-account", "asc-jwt"):
            self.assertFalse(simple_credential({"shape": "op", "credential_format": fmt}))
        self.assertFalse(simple_credential({"shape": "op", "prefix": "fixture-"}, sessions=True))

    def test_narrowing_inherits_omitted_keys_and_discovery_uses_effective_scope(self):
        lane, scope = self.github()
        override = {"repositories": ["ACME/one"], "branch_prefixes": ["work/a/", "topic-alice"],
                    "allow_release_tag": False, "default_branch_push": False}
        override.update(merge_checks=["ci", "test"], allow_merge_check_bypass=False)
        self.second["parameters"] = {lane: override}
        runtime = self.runtime()
        grants = runtime[lane]["callers"]
        self.assertEqual(grants["502"]["parameters"], {lane: {**scope, **override}})
        self.assertEqual(grants["501"], {"seats": [lane]})
        self.assertEqual(runtime[lane]["seats"][lane]["parameters"], scope)
        payload = {"operation": "portico.help", "model": "portico",
                   "input": {"model": lane, "operation": "github.push"}}
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            for uid, expected in ((502, {**scope, **override}), (501, scope)):
                with patch("os.geteuid", return_value=uid):
                    result = invoke(base, payload, None, snapshot=self.snapshot,
                                    socket_path=None, exchange=None, lane_owners=None)
                    self.assertEqual(result.result["parameters"], expected)

    def test_invalid_or_wider_github_scopes_are_rejected(self):
        lane, scope = self.github()
        scope.update(allow_merge_check_bypass=False, allow_merge=False, allow_release_tag=False, default_branch_push=False)
        for value in (None, [], {"repositories": []}, {"repositories": ["acme/one", "acme/outside"]},
                      {"repositories": ["acme/one", "ACME/ONE"]}, {"branch_prefixes": []},
                      {"branch_prefixes": ["work"]}, {"branch_prefixes": ["work/a", "Work/b"]},
                      {"branch_prefixes": ["work/../"]}, {"allow_merge": True}, {"allow_release_tag": True},
                      {"allow_merge_check_bypass": True}, {"merge_checks": []}, {"merge_checks": ["other"]},
                      {"default_branch_push": True}, {"allow_merge": 0}, {"typo": False}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.second["parameters"] = {lane: value}
                self.files()

    def test_overrides_require_a_granted_concrete_seat_and_codec_support(self):
        lane, _ = self.github()
        self.second["seats"] = ["colab-*", "qwen4-max"]
        for seat in (lane, "unknown", "colab-*", "colab-cpu", "qwen4-max"):
            with self.subTest(seat=seat), self.assertRaises(ValueError):
                self.second["parameters"] = {seat: {}}
                self.files()

    def test_session_limits_are_per_lane_and_require_a_session_seat(self):
        self.settings["accounts"]["colab-gpu"]["sessions"]["max_active"] = 8
        self.second["sessions"] = {"max_active": 8}
        runtime = self.runtime()
        colab = runtime["colab-gpu"]
        self.assertEqual(colab["sessions"]["max_active"], 8)
        self.assertEqual(colab["callers"]["502"]["sessions"], {"max_active": 8})
        self.assertEqual(colab["callers"]["501"]["sessions"], {"max_active": 2})
        self.assertNotIn("sessions", runtime["opencode-go-api"]["callers"]["502"])
        self.second["seats"] = ["qwen4-max"]
        with self.assertRaises(ValueError):
            self.files()

    def test_invalid_caller_session_limits(self):
        for value in (None, {}, [], {"max_active": 1, "extra": 1},
                      *({"max_active": n} for n in (0, 9, True, 2.0, "2", None))):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.second["sessions"] = value
                self.files()

    def test_legacy_caller_retains_full_scope_and_account_capacity(self):
        lane, scope = self.github()
        self.settings.pop("callers")
        self.settings.update(caller_uid=501, caller_gid=20)
        self.settings["accounts"]["colab-gpu"]["sessions"]["max_active"] = 4
        runtime = self.runtime()
        self.assertEqual(runtime[lane]["callers"]["501"], {"seats": [lane]})
        self.assertEqual(runtime[lane]["seats"][lane]["parameters"], scope)
        self.assertEqual(runtime["colab-gpu"]["callers"]["501"]["sessions"], {"max_active": 4})

    def test_legacy_pair_is_equivalent_to_one_unrestricted_caller(self):
        del self.settings["callers"]["second"]
        files = self.files()
        self.settings.pop("callers")
        self.settings.update(caller_uid=self.first["uid"], caller_gid=self.first["gid"])
        self.assertEqual(files, self.files())
        for lane, row in self.runtime().items():
            seats = sorted(seat.id for seat in self.snapshot.seats.values() if seat.preset.id == lane)
            expected = {"seats": seats}
            if "sessions" in row:
                expected["sessions"] = {"max_active": 2}
            self.assertEqual(row["callers"], {"501": expected})

    def test_mixed_legacy_and_new_fields_rejected_even_if_null(self):
        for fields in (dict(caller_uid=501), dict(caller_gid=None), dict(caller_uid=501, caller_gid=502)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                render(**self.settings, **fields, snapshot=self.snapshot)

    def test_rejects_invalid_identities_and_fields(self):
        dedicated = [self.settings["bridge_uid"], self.settings["accounts"]["colab-gpu"]["uid"]]
        for field in ("uid", "gid"):
            for value in (None, True, 0, -1, 2**32, "1", *dedicated):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.settings["callers"]["second"] = dict(self.second, **{field: value})
                    self.files()
        for invalid in ({}, {"1": self.first}, {"A": self.first}, {"x" * 33: self.first},
                        {"a": self.first, "b": self.first}, {"a": {"uid": 501}},
                        {"a": dict(self.first, parameters=[])}, {"a": dict(self.first, sessions={})},
                        {"a": dict(self.first, typo=1)}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.settings["callers"] = invalid
                self.files()

    def test_rejects_empty_unknown_duplicate_and_overlapping_seats(self):
        for seats in ([], None, "colab-*", [False], ["colab-gpu"], ["missing-*"], ["colab-*", "missing"],
                      ["colab-cpu"] * 2, ["colab-*"] * 2, ["colab-*", "colab-cpu"], ["col*b-*"]):
            with self.subTest(seats=seats), self.assertRaises(ValueError):
                self.second["seats"] = seats
                self.files()

    def test_prefix_expands_only_on_its_lane_and_preserves_socket_group(self):
        files = self.files()
        runtime = json.loads(files["lane-runtime.json"][1])
        self.assertEqual(runtime["colab-gpu"]["callers"]["502"]["seats"],
                         sorted(self.settings["accounts"]["colab-gpu"]["seats"]))
        self.assertEqual(runtime["opencode-go-api"]["callers"]["502"], {"seats": ["qwen4-max"]})
        self.assertNotIn("502", runtime["gemini-api"]["callers"])
        del self.settings["callers"]["second"]
        single = self.files()
        for name in files:
            if name.endswith(".plist"):
                self.assertEqual(files[name], single[name])

    def test_gateway_filters_routes_and_models_and_rejects_outsider(self):
        path, exchange = Mock(), Mock()

        def main(*, service_factory, **kwargs):
            service = service_factory(Config(token="synthetic-local-token"))
            self.assertEqual(set(service.enabled), {"qwen4-max"})
            self.assertEqual(set(service.routes), {"opencode-go-api"})
            return 0

        with TemporaryDirectory() as tmp, patch("portico.broker.main", side_effect=main) as start:
            base = Path(tmp)
            (base / "lane-runtime.json").write_text(json.dumps(self.runtime()))
            for uid, expected in ((502, 0), (503, 2)):
                with patch("os.geteuid", return_value=uid):
                    status = gateway(base, snapshot=self.snapshot, socket_path=path, lane_owners=lambda row: row["uid"],
                                     build_service=lambda *args, **kw: build_lane_service(*args, exchange=exchange, **kw))
                    self.assertEqual(status, expected)
            start.assert_called_once()
            self.assertEqual({call.args[1] for call in path.call_args_list}, {"colab-gpu", "opencode-go-api"})
            exchange.assert_not_called()

    def test_cli_discovery_and_dispatch_check_uid_and_seat_before_socket(self):
        self.second["seats"] = ["colab-cpu"]
        path, exchange = Mock(), Mock()
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "lane-runtime.json").write_text(json.dumps(self.runtime()))

            def call(uid, action, model="portico", **inputs):
                payload = {"operation": action, "model": model, "input": inputs}
                with patch("os.geteuid", return_value=uid):
                    return invoke(base, payload, Config(token="synthetic-local-token"), snapshot=self.snapshot,
                                  socket_path=path, exchange=exchange, lane_owners=lambda row: row["uid"])

            for uid in (501, 502):
                visible = {row["id"] for row in call(uid, "portico.list").result["seats"]}
                models = call(uid, "portico.help", operation="session.list").result["models"]
                self.assertIn("colab-cpu", visible)
                self.assertEqual("colab-t4" in visible, uid == 501)
                self.assertEqual("colab-t4" in models, uid == 501)
            for args in ((503, "portico.list"), (503, "session.list", "colab-cpu"),
                         (502, "session.list", "colab-t4")):
                with self.assertRaises(ProviderFailure) as denied:
                    call(*args)
                self.assertEqual(denied.exception.code, ErrorCode.UNAUTHORIZED)
            path.assert_not_called()
            exchange.assert_not_called()
            call(502, "session.list", "colab-cpu")
            exchange.assert_called_once()
