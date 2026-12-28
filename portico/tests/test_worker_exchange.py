from dataclasses import asdict, replace
from socket import socketpair
from threading import Thread
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase

from portico.contracts import ErrorCode, ProviderFailure, ProviderResult, Usage
from portico.managed_worker import receive, send
from portico.operation import Operation
from portico.worker_exchange import WorkerAssignment, exchange_with_worker, serve_worker_exchange


class WorkerExchangeTests(TestCase):
    def setUp(self):
        self.assignment = WorkerAssignment("generation", "request", "lane", "driver", "chat.generate",
                                           "seat", monotonic() + 2, 1024, 1024, "private-lease")
        self.result = ProviderResult("answer", "stop", 0, Usage(total_tokens=4))

    def exchange(self, worker, snapshot=None):
        entry, channel = socketpair()
        with entry, channel:
            thread = Thread(target=worker, args=(channel,))
            thread.start()
            try:
                return exchange_with_worker(entry, self.assignment, {"text": "question"}, snapshot=snapshot)
            finally:
                thread.join()

    def test_typed_result(self):
        def complete(assignment, payload):
            self.assertEqual(assignment, self.assignment)
            self.assertEqual(payload, {"text": "question"})
            return self.result

        self.assertEqual(self.exchange(
            lambda channel: serve_worker_exchange(channel, self.assignment, complete)), self.result)
        self.assertNotIn(self.assignment.lease, repr(self.assignment))

    def test_exception_is_replaced_with_fixed_error(self):
        def complete(assignment, payload):
            raise RuntimeError("synthetic-private-value")

        with self.assertRaisesRegex(ProviderFailure, "^upstream_failure$"):
            self.exchange(lambda channel: serve_worker_exchange(channel, self.assignment, complete))

    def test_wrong_assignment_and_trailing_data_are_rejected(self):
        for change_assignment in (True, False):
            with self.subTest(change_assignment=change_assignment):
                def worker(channel):
                    with channel:
                        expires = self.assignment.expires_at
                        request = receive(channel, expires)
                        assignment = request["assignment"]
                        if change_assignment:
                            assignment["seat"] = "wrong"
                        send(channel, {"assignment": assignment, "result": asdict(self.result)}, expires)
                        if not change_assignment:
                            channel.sendall(b"x")

                with self.assertRaises(ProviderFailure) as failure:
                    self.exchange(worker)
                self.assertEqual(failure.exception.code, ErrorCode.UPSTREAM_FAILURE)

    def test_error_details_are_filtered_on_both_sides(self):
        code = ErrorCode.UPSTREAM_FAILURE
        secret = "private upstream body"
        large = "a" * 300
        contract = Operation(1024, lambda _: None, lambda *_: None)
        snapshot = SimpleNamespace(operation_preset=lambda *_: SimpleNamespace(
            operations={self.assignment.operation: contract}))

        def exchange_details(value, *, raw=False):
            def complete(*_):
                raise ProviderFailure(code, details=value)

            def worker(channel):
                if raw:
                    with channel:
                        expires = self.assignment.expires_at
                        receive(channel, expires)
                        send(channel, {"assignment": asdict(self.assignment), "error": code.value,
                                       "error_details": value}, expires)
                else:
                    serve_worker_exchange(channel, self.assignment, complete, snapshot=snapshot)

            with self.assertRaises(ProviderFailure) as caught:
                self.exchange(worker, snapshot)
            self.assertEqual(caught.exception.code, code)
            return caught.exception.details

        self.assertIsNone(exchange_details({"stage": "connection"}, raw=True))
        contract = replace(contract, error_details={code: {
            "stage": ("connection",), "kind": ("timeout",), "http_status": range(100, 600),
            "retryable": bool, "left": (large,), "right": (large,),
        }})
        for raw in (False, True):
            with self.subTest(raw=raw):
                self.assertEqual(exchange_details({"stage": "connection", "kind": secret, "http_status": True,
                                                   "retryable": False, "body": secret}, raw=raw),
                                 {"stage": "connection", "retryable": False})
                self.assertIsNone(exchange_details({"left": large, "right": large}, raw=raw))
