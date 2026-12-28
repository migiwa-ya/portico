import subprocess
import sys
from unittest import TestCase

from lanes import hooks
from lanes.presets import using
from lanes.source import ROOT
from presets.colab.colab_policy import LISTEN


class RelayTests(TestCase):
    def test_relay_imports(self):
        script = """
import sys
from pathlib import Path
from runtime.linux import egress_proxy_entry as entry
relay = entry.relay_module("session-origin")
config = dict(lane_uid=1234, fixed_addresses=["192.0.2.1"])
proxy = relay.build_proxy(entry.Proxy, config, ())
assert set(relay.listeners(Path("/root"), config, lambda *_: None)) == {relay.CONNECT_FD, relay.CONTROL_FD}
assert proxy.permissions is not None
assert not any(m.startswith("presets.github") for m in sys.modules)
assert not {"lanes.registration", "lanes.plugins", "lanes.hooks", "presets.colab.colab_origin"} & sys.modules.keys()
assert not any(m.endswith((".runtime", ".deploy")) for m in sys.modules)
"""
        subprocess.run([sys.executable, "-B", "-c", script], check=True, cwd=ROOT)

    def test_reserved_ports_match_listeners(self):
        with using({"colab": {}}):
            self.assertEqual(hooks.reserved_ports(), {LISTEN[1]})
