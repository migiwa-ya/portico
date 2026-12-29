"""Offline template CLI, registration and payload checks."""

from tests import require_presets
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lanes.hooks import TemplateArgument
from setup import template_cli
from setup.linux import settings as linux, verify_review as linux_review
from setup.mac import settings as mac, verify_review as mac_review
from setup.mac.sections import MacSection
from setup.mac.tests.test_lane_deployment import PYTHON

ROOT = Path(__file__).resolve().parents[1]


class TemplateTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "site.json"

    def test_default_source(self):
        for module, args in ((mac, ({},)), (linux, ())):
            default = module.template(*args)
            self.assertEqual(default, module.template(*args, source="file"))
            for lane, account in default["accounts"].items():
                self.assertEqual(account["binding"], dict(kind="file", name=lane))
            for flags in ([], ["--source", "file"]):
                with patch.object(sys, "argv", ["settings", "template", *flags]), redirect_stdout(StringIO()) as output:
                    module.main()
                self.assertEqual(json.loads(output.getvalue())["accounts"], default["accounts"])
            with self.assertRaisesRegex(ValueError, "unknown credential source"):
                module.template(*args, source="missing")

    def test_public_templates_pass_review(self):
        for module, review, args in ((mac, mac_review, {}),
                                     (linux, linux_review, {"source": "file"})):
            for enabled in (True, False):
                with self.subTest(module=module, source=args, enabled=enabled):
                    if module is mac:
                        settings = mac.template({}, enabled_only=enabled)
                        settings["python"] = PYTHON.copy()
                    else:
                        settings = linux.template(enabled_only=enabled, **args)
                        self.assertEqual(settings["resolvers"], ["192.0.2.53", "2001:db8::53"])
                    for account in settings["accounts"].values():
                        if "account_id" in account:
                            account["account_id"] = "00000000-0000-4000-8000-000000000123"
                        if account.get("prefix") == "REPLACE":
                            account["prefix"] = "example-"
                    review.approved_files(settings)

    def test_overlay_is_explicit(self):
        require_presets("colab", "gemini")
        self.path.write_text(json.dumps(dict(label="local.portico.demo", bridge_uid=710,
                                             lane_uids={"gemini-api": 711}, bootstrap="secrets/demo")))
        with patch.object(sys, "argv", ["settings", "template", "--with-colab", "--site", str(self.path)]), \
                redirect_stdout(StringIO()) as stdout:
            mac.main()
        settings = json.loads(stdout.getvalue())
        self.assertEqual(settings["label"], "local.portico.demo")
        self.assertEqual(settings["bridge_uid"], 710)
        self.assertEqual(settings["accounts"]["gemini-api"]["uid"], 711)
        self.assertEqual(settings["accounts"]["colab-gpu"]["binding"], {"kind": "file", "name": "colab-gpu"})
        self.assertNotEqual(mac.template({})["label"], settings["label"])

    def test_linux_dns_and_flush_overlay(self):
        for units in ([], ["nftables.service"]):
            self.path.write_text(json.dumps(dict(resolvers=["127.0.0.53"], nftables_flush_units=units)))
            settings = linux.template(site=self.path)
            self.assertEqual(settings["nftables_flush_units"], units)
            self.assertEqual(settings["resolvers"], ["127.0.0.53"])

    def test_invalid_site(self):
        for data in ('[]', 'null', '{"bad":0}', '{"root":true}', '{"resolvers":[42]}',
                     '{"resolvers":["not an address"]}', '{"bridge_uid":true}', '{"caller_gid":-1}',
                     '{"caller_uid":7,"bridge_uid":7}', '{"label":"a","label":"b"}',
                     '{"lane_uids":{"missing":20}}', '{"lane_uids":{"gemini-api":false}}',
                     '{"lane_uids":{"gemini-api":42,"jev-api":42}}',
                     '{"lane_uids":{"gemini-api":42,"gemini-api":43}}'):
            self.path.write_text(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                linux.template(site=self.path)

    def test_duplicate_argument(self):
        arg = TemplateArgument("--with-demo", 1)
        section = MacSection(arguments=(arg, arg))
        with self.assertRaises(ValueError):
            template_cli.run("example", "mac", [("example", section)], self.fail)

    def test_payload(self):
        excluded = {"setup/template_cli.py", "setup/mac/settings.py", "setup/linux/settings.py"}
        for packages in (mac_review.package_files(ROOT), linux_review.package_files(ROOT)):
            paths = {path for path, _ in packages}
            for path in paths:
                self.assertNotIn(path.as_posix(), excluded)
                self.assertNotEqual(path.parts[0], "site")
            deploy = Path("presets/openai_image/deploy.py")
            self.assertEqual(deploy in paths, (ROOT / deploy).is_file())

    def test_redeploy_requires_five_arguments(self):
        for platform in ("mac", "linux"):
            script = ROOT / "setup" / platform / "redeploy.sh"
            args = ["a" * 40, "b" * 64, "c" * 64, "/source.tar", "/stage", "extra"]
            for count in (0, 1, 2, 3, 4, 6):
                command = ["/bin/sh", script, "--python", sys.executable, *args[:count]]
                result = subprocess.run(command, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"usage:", result.stderr)
