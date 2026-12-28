from pathlib import Path
from socket import socketpair
from struct import pack
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from portico.contracts import ErrorCode, ProviderFailure
from runtime.common.worker_auth import read_credential
from runtime.common.worker_process import WorkerProcess


class DiagnosticInjectionTests(TestCase):
    def test_credential_events_use_the_injected_sink_at_frame_boundaries(self):
        for count in (0, 1, 512, 513):
            with self.subTest(count=count):
                events = []
                first, second = socketpair()
                with first, second:
                    second.sendall(pack("!I", count) + b"a" * count)
                    second.shutdown(1)
                    observe = lambda event, **details: events.append((event, details))
                    if 1 <= count <= 512:
                        self.assertEqual(read_credential(first, lambda: 1, lane="lane", observe=observe),
                                         "a" * count)
                        self.assertEqual(events, [("worker_key_received", {"lane": "lane"})])
                    else:
                        with self.assertRaises(ProviderFailure) as failure:
                            read_credential(first, lambda: 1, lane="lane", observe=observe)
                        self.assertIs(failure.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
                        self.assertEqual(events[0][0], "worker_key_length_invalid")
                        self.assertEqual(events[0][1]["lane"], "lane")
                        self.assertIsInstance(events[0][1]["error"], ValueError)
                    self.assertEqual(first.fileno(), -1)

    def test_process_events_distinguish_exit_codes_and_signals_after_reaping(self):
        for status in (-9, 0, 3):
            with self.subTest(status=status), TemporaryDirectory() as directory:
                job = SimpleNamespace(lane_id="lane", expires_at=monotonic() + 1)
                events = []
                child = Mock()
                child.wait.return_value = status
                revoke = Mock()

                def observe(event, **details):
                    child.wait.assert_called_once_with(timeout=2)
                    if event == "worker_reclaimed":
                        revoke.assert_called_once_with(job)
                        self.assertEqual(list(Path(directory).iterdir()), [])
                    events.append((event, details))

                process = WorkerProcess(directory, lambda *_: child, revoke, observe=observe)
                with process.launch(job, 420):
                    self.assertEqual(events, [])
                field, value = ("signal", -status) if status < 0 else ("exit_code", status)
                self.assertEqual(events, [("worker_exited", {"lane": "lane", field: value}),
                                          ("worker_reclaimed", {"lane": "lane"})])

    def test_unreaped_process_does_not_report_reclamation(self):
        with TemporaryDirectory() as directory:
            job = SimpleNamespace(lane_id="lane", expires_at=monotonic() + 1)
            child = Mock()
            child.wait.side_effect = TimeoutError()
            observe, revoke = Mock(), Mock()
            process = WorkerProcess(directory, lambda *_: child, revoke, observe=observe)
            with self.assertRaises(TimeoutError):
                with process.launch(job, 420):
                    pass
            revoke.assert_called_once_with(job)
            observe.assert_not_called()
            self.assertEqual(len(list(Path(directory).iterdir())), 1)
