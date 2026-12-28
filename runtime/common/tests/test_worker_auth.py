from unittest import TestCase


class CredentialFrameTests(TestCase):
    def read(self, value):
        import socket
        from runtime.common.worker_auth import read_credential
        from portico.managed_worker import SIZE
        left, right = socket.socketpair()
        with left, right:
            right.sendall(SIZE.pack(len(value)) + value)
            right.shutdown(socket.SHUT_WR)
            return read_credential(left, lambda: 5)

    def test_dotted_api_key_is_accepted_and_spaces_are_not(self):
        self.assertEqual(self.read(b"AQ.Ab8synthetic_value-0123456789"), "AQ.Ab8synthetic_value-0123456789")
        with self.assertRaises(Exception):
            self.read(b"AQ.Ab8 synthetic")
