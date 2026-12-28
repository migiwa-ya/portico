"""Exercise discovery at the shared CLI ingress and check all reviewed help."""

from tests import require_presets

PUBLIC = ("anthropic", "colab", "gemini", "github", "jev",
          "openai_compatible", "openai_image")
require_presets(*PUBLIC)

from copy import deepcopy
from dataclasses import replace
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes import discovery
from lanes.passthrough import ROUTES
from lanes.registration import DRIVERS, read_source, source_snapshot
from portico.cli import run
from portico.contracts import ProviderFailure
from lanes.presets import registry_bytes, using
from portico.managed import CatalogError, load_snapshot, registration_index
from portico.passthrough import Request
from portico.plugins import build_drivers
from portico.public import _chat_request, _messages, json_bytes, read_json
from runtime.common.cli_entry import invoke
from presets.openai_image.tests.test_openai_image import settings as image_settings
from setup.linux import verify_review as linux_review
from setup.mac import verify_review as mac_review


SOURCE = Path(__file__).resolve().parents[3]
SECRETS = ("sk-fixture-secret-QXYZ", "store-item-fixture-QXYZ", "763451297",
           "/Library/Portico/internal-fixture-QXYZ", "credential-project-QXYZ")
LIST = "portico.list"
HELP = "portico.help"


def parameters(preset):
    if preset.id == "github-repo-ops":
        return {"repositories": ["example/demo"], "branch_prefixes": ["work/"],
                "allow_merge": True, "allow_release_tag": True, "default_branch_push": False}
    return deepcopy(preset.parameters_template)


class DiscoveryTests(TestCase):
    selected = PUBLIC
    parameters = staticmethod(parameters)

    @classmethod
    def setUpClass(cls):
        if cls.selected:
            cls.enterClassContext(using(dict.fromkeys(cls.selected, {})))
        cls.snapshot = source_snapshot()
        cls.rows = {row["id"]: row for row in registration_index(registry_bytes())}
        cls.presets = {seat.preset.id: seat.preset for seat in cls.snapshot.seats.values()}

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.exchange = Mock(side_effect=AssertionError("discovery attempted daemon exchange"))
        self.socket_path = Mock(side_effect=AssertionError("discovery resolved a daemon socket"))
        self.lane_owners = Mock(side_effect=AssertionError("discovery resolved daemon owners"))
        self.runtime = {}
        for seat in self.snapshot.seats.values():
            preset = seat.preset
            runtime = self.runtime.setdefault(preset.id, {"callers": {SECRETS[2]: {"seats": []}}, "uid": 763451298,
                "binding": {"item": SECRETS[1]}, "token": SECRETS[0], "socket": SECRETS[3]})
            runtime["callers"][SECRETS[2]]["seats"].append(seat.id)
            if preset.validate_parameters is not None and (seat.state != "disabled" or preset.sessions):
                state = "disabled" if seat.state == "disabled" else "enabled"
                runtime.setdefault("seats", {})[seat.id] = {"state": state, "parameters": self.parameters(preset)}
        colab = self.runtime["colab-gpu"]
        colab["credential_headers"] = {"x-goog-user-project": SECRETS[4]}
        colab["sessions"] = {"max_active": 2, "seats": {
            seat: {"max_age_s": 3600, "idle_timeout_s": 900, "create_enabled": True, "scope_id": SECRETS[1]}
            for seat in colab["seats"]}}
        self.runtime["openai-image"].update(image_settings())

    def invoke(self, payload, config=None):
        return invoke(self.root, payload, config, socket_path=self.socket_path,
                      exchange=self.exchange, lane_owners=self.lane_owners, snapshot=self.snapshot)

    def query(self, operation, value, model="portico"):
        (self.root / "lane-runtime.json").write_bytes(json_bytes(self.runtime))
        output = BytesIO()
        payload = {"operation": operation, "model": model, "input": value}
        with patch.object(os, "geteuid", return_value=int(SECRETS[2])):
            status = run([], BytesIO(json_bytes(payload)), output, {}, invoke_cli=self.invoke)
        return status, output.getvalue(), read_json(output.getvalue())

    def result(self, operation, value):
        status, raw, envelope = self.query(operation, value)
        self.assertEqual(status, 0, envelope)
        self.assertEqual(set(envelope), {"operation", "model", "result", "usage"})
        self.assertEqual((envelope["operation"], envelope["model"], envelope["usage"]),
                         (operation, "portico", {}))
        self.assertLessEqual(len(raw), 64 * 1024)
        for secret in SECRETS:
            self.assertNotIn(secret.encode(), raw)
        return envelope["result"]

    def test_list_at_cli_without_plugins_or_lanes(self):
        registry = json_bytes({"schema_version": 1, "lanes": []})
        self.snapshot = load_snapshot(registry, self.fail, build_drivers(()))
        payload = {"operation": LIST, "model": "portico", "input": {}}
        with patch("lanes.discovery.read_source", return_value=registry):
            result = discovery.invoke(payload, self.snapshot, {}, int(SECRETS[2]))
            self.assertEqual(result.result, {"seats": []})

            # Keep a caller grant for CLI authentication even though the seat is gone.
            self.runtime = {"removed": {"callers": {SECRETS[2]: {"seats": ["removed"]}}}}
            self.assertEqual(self.result(LIST, {}), {"seats": []})

    def test_list_at_cli_filters_deployment_state_and_uid_without_exchange(self):
        del self.runtime["gemini-api"]
        self.runtime["jev-api"]["callers"] = {"1001": {"seats": ["jev-1.14.0"]}}
        self.runtime["openai-image"]["callers"] = {}
        self.runtime["colab-gpu"]["seats"]["colab-a100"]["state"] = "disabled"
        self.runtime["colab-gpu"]["seats"]["colab-t4"]["state"] = "pending-verification"
        result = self.result(LIST, {})
        seats = {row["id"]: row for row in result["seats"]}
        for lane in ("gemini-api", "jev-api", "openai-image"):
            self.assertNotIn(lane, {row["lane"] for row in seats.values()})
        self.assertNotIn("colab-a100", seats)
        self.assertEqual(seats["colab-t4"]["state"], "pending-verification")
        self.assertEqual(seats["colab-t4"]["shape"], "session")
        self.assertIn("colab.exec", seats["colab-t4"]["operations"])
        self.assertNotIn("colab.worker-exec", seats["colab-t4"]["operations"])
        self.assertIn("/v1/chat/completions", seats["qwen4-max"]["operations"]["chat.generate"])
        for route in ROUTES:
            self.assertEqual(seats[route]["shape"], "passthrough")
        self.assertEqual(seats["github-repo-ops"]["shape"], "op")
        self.exchange.assert_not_called()
        self.lane_owners.assert_not_called()
        self.socket_path.assert_not_called()

    def test_help_at_cli_errors_and_visibility(self):
        del self.runtime["jev-api"]
        for value, code in (
                ({}, "invalid_request"),
                ({"operation": False}, "invalid_request"),
                ({"operation": "no-such-operation"}, "invalid_request"),
                ({"operation": "colab.worker-exec"}, "invalid_request"),
                ({"operation": "jev.ask", "model": None}, "invalid_request"),
                ({"operation": "jev.ask", "extra": True}, "invalid_request"),
                ({"operation": "github.repo.get", "model": "missing"}, "unknown_model"),
                ({"operation": "jev.ask", "model": "jev-1.14.0"}, "unknown_model"),
                ({"operation": "github.repo.get", "model": "colab-cpu"}, "invalid_request")):
            with self.subTest(value=value):
                status, _, envelope = self.query(HELP, value)
                self.assertEqual((status, envelope["error_code"]), (1, code))
        self.assertEqual(self.query(LIST, {"extra": True})[2]["error_code"], "invalid_request")
        self.assertEqual(self.query(LIST, {}, model="github-repo-ops")[2]["error_code"], "unknown_model")
        self.assertEqual(self.result(HELP, {"operation": "jev.ask"}),
                         {"operation": "jev.ask", "models": [], "lanes": {}})
        self.assertEqual(self.result(HELP, {"operation": "github.repo.get"})["models"], ["github-repo-ops"])
        self.exchange.assert_not_called()

    def test_help_uses_live_validation_tables_and_error_contracts(self):
        from presets.github import inputs
        with patch.dict(inputs.INPUTS, {"issue.list": (("labels",), ("state", "page", "per_page"))}):
            result = self.result(HELP, {"operation": "github.issue.list"})
            operation = result["lanes"]["github-repo-ops"]
            self.assertIn("labels", operation["allowed"]["required"])
            self.assertIs(operation["input"]["labels"]["required"], True)
        result = self.result(HELP, {"operation": "image.edit"})
        error = result["lanes"]["openai-image"]["errors"]["invalid_request"]
        self.assertEqual(error["required"], ["field", "reason"])
        self.assertIn("input_too_large", error["fields"]["reason"]["values"])

    def test_help_projects_only_public_settings_and_parameters(self):
        colab = self.result(HELP, {"operation": "session.create", "model": "colab-cpu"})
        self.assertEqual(colab["settings"], {"sessions.max_active": 2,
            "sessions.seats.$model.max_age_s": 3600, "sessions.seats.$model.idle_timeout_s": 900,
            "sessions.seats.$model.create_enabled": True})
        self.assertEqual(colab["parameters"], {})
        github = self.result(HELP, {"operation": "github.pr.merge", "model": "github-repo-ops"})
        self.assertEqual(github["parameters"], self.parameters(self.presets["github-repo-ops"]))
        self.assertEqual(github["settings"], {})
        image = self.result(HELP, {"operation": "image.budget", "model": "openai-image"})
        self.assertEqual(image["settings"], {"image_budget.daily_images": 5, "image_budget.daily_usd": "5"})
        self.assertEqual(image["parameters"], {"max_n": 1})
        self.exchange.assert_not_called()

    def test_every_help_response_fits_and_oversize_is_rejected_whole(self):
        from lanes.discovery import public_operations
        names = set()
        for seat in self.snapshot.seats.values():
            if seat.state == "disabled":
                continue
            for operation in public_operations(seat.preset):
                with self.subTest(operation=operation, model=seat.id):
                    self.result(HELP, {"operation": operation, "model": seat.id})
                names.add(operation)
        for operation in sorted(names):
            with self.subTest(operation=operation):
                self.result(HELP, {"operation": operation})
        with patch.object(discovery, "allowed_values", return_value={"example": "あ" * (64 * 1024 // 3)}):
            status, _, envelope = self.query(HELP, {"operation": "github.issue.list"})
            self.assertEqual((status, envelope["error_code"]), (1, "response_too_large"))
            self.assertNotIn("result", envelope)

    def test_help_exact_coverage_and_example_field_contracts(self):
        from lanes.discovery import allowed_values, help_for, input_fields, public_operations
        self.assertEqual(self.rows.keys(), self.presets.keys())
        for lane, row in self.rows.items():
            preset = self.presets[lane]
            operations = public_operations(preset)
            help_data = help_for(row, preset)
            for name, contract in operations.items():
                spec = help_data["operations"][name]
                with self.subTest(operation=name, lane=lane):
                    self.assertTrue(spec["summary"] and spec["result"] and spec["examples"])
                    fields = input_fields(spec, allowed_values(preset, name, contract))
                    self.assertEqual(fields.keys(), spec["input"].keys())

                    def validate(example):
                        if preset.shape == "chat":
                            request = _chat_request(example)
                            model = next(model for model in self.snapshot.settings.values()
                                         if model.lane_id == lane)
                            _messages(request.messages, model, 1024 * 1024)
                        elif preset.shape == "passthrough":
                            if set(example) != {"headers", "body"}:
                                raise ValueError("expected headers and body")
                            Request(None, example["headers"], json_bytes(example["body"]), ROUTES[lane]).validate()
                        elif preset.validate_parameters is not None and not name.startswith("session."):
                            contract.validate_input(example, self.parameters(preset))
                        else:
                            contract.validate_input(example)

                    for key, field in fields.items():
                        self.assertIs(type(field["required"]), bool)
                        self.assertTrue(field["description"] and field["type"])
                        if contract is not None or field["required"]:
                            self.assertTrue(any(key in example for example in spec["examples"]))
                    for example in spec["examples"]:
                        self.assertLessEqual(example.keys(), fields.keys())
                        if contract is not None:
                            self.assertLessEqual(len(json_bytes(example)), contract.input_limit_bytes)
                        validate(example)
                        for key, field in fields.items():
                            reduced = {name: value for name, value in example.items() if name != key}
                            if field["required"]:
                                with self.assertRaises((ValueError, KeyError, ProviderFailure)):
                                    validate(reduced)
                            elif key in example:
                                validate(reduced)
                        with self.assertRaises((ValueError, KeyError, ProviderFailure)):
                            validate({**example, "unexpected_fixture_key": True})

    def test_portico_seat_id_is_reserved_in_registration(self):
        def drivers_for_reserved_seat(key, register):
            def register_reserved(row, definition):
                binding, chat, codec, models = register(row, definition)
                return binding, chat, codec, [replace(models[0], id="portico")]
            return {**DRIVERS, key: register_reserved}

        for driver in ("openai-compatible", "github", *ROUTES, "colab"):
            with self.subTest(driver=driver), self.assertRaisesRegex(CatalogError, "reserved seat ID"):
                load_snapshot(registry_bytes(), read_source, drivers_for_reserved_seat(driver, DRIVERS[driver]))

    def test_all_help_files_are_in_both_review_payload_lists(self):
        paths = {Path(row["definition"]).with_name("help.json") for row in self.rows.values()}
        for review in (mac_review, linux_review):
            with self.subTest(platform=review.__name__):
                files = dict(review.package_files(SOURCE))
                self.assertLessEqual(paths | {Path("lanes/discovery.py")}, files.keys())
