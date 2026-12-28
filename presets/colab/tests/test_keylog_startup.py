from unittest import TestCase

from tests import test_keylog_startup


class ProbeStartup(TestCase):
    def test_keylog(self):
        for platform in ("linux", "darwin", "win32"):
            test_keylog_startup.KeyLogStartupTests.assert_import(
                self, "presets.colab.tools.probe_colab", platform, platform != "win32")
