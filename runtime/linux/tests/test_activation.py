import os
import socket
from unittest import TestCase
from unittest.mock import Mock, patch

from setup.linux.tests import require_linux

require_linux()

from runtime.linux.activation import listeners


class ActivationTests(TestCase):
    def environment(self, **changes):
        return dict(LISTEN_PID=str(os.getpid()), LISTEN_FDS="1", LISTEN_FDNAMES="Requests", **changes)

    def test_exact_named_listener_transferred_and_environment_removed(self):
        channel = Mock(family=socket.AF_UNIX, type=socket.SOCK_STREAM)
        channel.getsockname.return_value = "/fixture.sock"
        with patch.dict(os.environ, self.environment()), \
             patch("runtime.linux.activation.os.set_inheritable") as inherit, \
             patch("runtime.linux.activation.socket.socket", return_value=channel):
            self.assertEqual(listeners({"Requests": "/fixture.sock"}), {"Requests": channel})
            inherit.assert_called_once_with(3, False)
            self.assertNotIn("LISTEN_PID", os.environ)
            self.assertNotIn("LISTEN_FDS", os.environ)
            self.assertNotIn("LISTEN_FDNAMES", os.environ)

    def test_pid_count_or_names_mismatch_never_uses_descriptor(self):
        for changes in ({"LISTEN_PID": "0"}, {"LISTEN_FDS": "2"}, {"LISTEN_FDNAMES": "Wrong"}):
            environment = self.environment()
            environment.update(changes)
            with self.subTest(changes=changes), patch.dict(os.environ, environment), \
                 patch("runtime.linux.activation.socket.socket") as opened, self.assertRaises(OSError):
                listeners({"Requests": "/fixture.sock"})
            opened.assert_not_called()

    def test_wrong_socket_path_is_closed(self):
        channel = Mock(family=socket.AF_UNIX, type=socket.SOCK_STREAM)
        channel.getsockname.return_value = "/unapproved.sock"
        with patch.dict(os.environ, self.environment()), \
             patch("runtime.linux.activation.os.set_inheritable"), \
             patch("runtime.linux.activation.socket.socket", return_value=channel), self.assertRaises(OSError):
            listeners({"Requests": "/fixture.sock"})
        channel.close.assert_called_once_with()
