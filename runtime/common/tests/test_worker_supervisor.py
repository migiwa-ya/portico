from contextlib import contextmanager
from socket import socketpair
from threading import Event, Thread
from time import monotonic
from unittest import TestCase

from portico.contracts import Deadline, ErrorCode, ProviderFailure, ProviderResult, Usage
from portico.worker_exchange import WorkerAssignment, serve_worker_exchange
from runtime.common.worker_supervisor import WorkerSupervisor


class WorkerSupervisorTests(TestCase):
    def assignment(self, request_id):
        deadline = Deadline(monotonic() + 5)
        return (WorkerAssignment("generation", request_id, "lane", "driver", "chat.generate", "seat",
                                 deadline.expires_at, 1024, 1024, request_id), deadline)

    def test_same_uid_waits_for_recovery(self):
        cleanup_started, allow_cleanup, second_started = Event(), Event(), Event()
        result = ProviderResult("ok", "stop", 0, Usage())
        outcomes = []

        @contextmanager
        def launch(assignment, uid):
            self.assertEqual(uid, 420)
            if assignment.request_id == "second":
                second_started.set()
            entry, worker = socketpair()
            with entry, worker:
                process = Thread(target=serve_worker_exchange, args=(worker, assignment, lambda *_: result))
                process.start()
                try:
                    yield entry
                finally:
                    process.join()
                    if assignment.request_id == "first":
                        cleanup_started.set()
                        if not allow_cleanup.wait(2):
                            raise RuntimeError("test cleanup timed out")

        supervisor = WorkerSupervisor({"lane": 420}, launch)

        def exchange(request_id):
            assignment, deadline = self.assignment(request_id)
            outcomes.append(supervisor.exchange(assignment, {}, deadline))

        first, second = (Thread(target=exchange, args=(request_id,)) for request_id in ("first", "second"))
        first.start()
        try:
            self.assertTrue(cleanup_started.wait(2))
            second.start()
            self.assertFalse(second_started.wait(0.05))
        finally:
            allow_cleanup.set()
            first.join()
            if second.ident is not None:
                second.join()
        self.assertTrue(second_started.is_set())
        self.assertEqual(outcomes, [result, result])

    def test_uncertain_cleanup_retires_uid(self):
        launches = []

        @contextmanager
        def launch(assignment, uid):
            launches.append(uid)
            entry, worker = socketpair()
            with entry, worker:
                worker.close()
                yield entry
                raise OSError("unverified cleanup")

        supervisor = WorkerSupervisor({"lane": 420}, launch)
        for request_id in ("first", "second"):
            assignment, deadline = self.assignment(request_id)
            with self.assertRaises(ProviderFailure) as failure:
                supervisor.exchange(assignment, {}, deadline)
            self.assertEqual(failure.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
        self.assertEqual(launches, [420])
