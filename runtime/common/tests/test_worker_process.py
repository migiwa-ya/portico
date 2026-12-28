from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from runtime.common.worker_process import WorkerProcess


class WorkerProcessTests(TestCase):
    def test_cleanup_reaps_child_closes_ipc_and_retires_grant(self):
        job = SimpleNamespace(lane_id="lane", expires_at=monotonic() + 5)
        child_process = Mock()
        events = []

        def spawn(assignment, uid, channel, scratch):
            self.assertIs(assignment, job)
            self.assertEqual(uid, 420)
            self.assertEqual(scratch.stat().st_mode & 0o777, 0o700)
            self.assertGreaterEqual(channel.fileno(), 0)
            channels.append(channel)
            paths.append(scratch)
            (scratch / "temporary").touch()
            return child_process

        def revoke(assignment):
            self.assertIs(assignment, job)
            self.assertEqual(channels[0].fileno(), -1)
            self.assertEqual(parent.fileno(), -1)
            self.assertEqual(events, ["kill", "reap"])

        paths, channels = [], []
        child_process.kill.side_effect = lambda: events.append("kill")
        def wait(**_):
            events.append("reap")
            return -9

        child_process.wait.side_effect = wait
        with TemporaryDirectory() as directory:
            launcher = WorkerProcess(directory, spawn, revoke)
            with launcher.launch(job, 420) as parent:
                self.assertTrue(paths[0].is_dir())
            self.assertFalse(paths[0].exists())

    def test_unreaped_child_keeps_scratch_and_revokes_grant(self):
        job = SimpleNamespace(lane_id="lane", expires_at=monotonic() + 5)
        child_process = Mock()
        child_process.wait.side_effect = TimeoutError()
        revoke = Mock()
        with TemporaryDirectory() as directory:
            launcher = WorkerProcess(directory, lambda *_: child_process, revoke)
            with self.assertRaises(TimeoutError):
                with launcher.launch(job, 420):
                    pass
            revoke.assert_called_once_with(job)
            self.assertEqual(len(list(Path(directory).iterdir())), 1)


class ProcessGroupExitTests(TestCase):
    """A client disconnect kills a CLI child mid-run; its zombie must not close the lane."""

    def run_group(self, answers):
        from unittest.mock import patch
        job = SimpleNamespace(lane_id="lane", expires_at=monotonic() + 5)
        child = Mock(pid=4242)
        child.wait.return_value = -9
        events = []
        calls = iter(answers)

        def killpg(pgid, sig):
            self.assertEqual(pgid, 4242)
            if sig == 0:
                answer = next(calls, answers[-1])
                if answer is not None:
                    raise answer
        with TemporaryDirectory() as directory, \
                patch("runtime.common.worker_process.os.killpg", side_effect=killpg), \
                patch("runtime.common.worker_process.sleep"), \
                patch("runtime.common.worker_process.monotonic", side_effect=[0, *range(1, 100)]):
            launcher = WorkerProcess(directory, lambda *_: child, Mock(), process_group=True,
                                     observe=lambda event, **_: events.append(event))
            try:
                with launcher.launch(job, 420):
                    pass
                outcome = "reclaimed"
            except OSError:
                outcome = "raised"
            left = len(list(Path(directory).iterdir()))
        return outcome, left, events

    def test_zombie_then_gone_is_reclaimed(self):
        outcome, left, _ = self.run_group([PermissionError(), ProcessLookupError()])
        self.assertEqual((outcome, left), ("reclaimed", 0))

    def test_zombies_only_until_deadline_is_reclaimed_and_recorded(self):
        outcome, left, events = self.run_group([PermissionError()])
        self.assertEqual((outcome, left), ("reclaimed", 0))
        self.assertIn("worker_group_zombies_only", events)

    def test_live_member_at_deadline_still_raises_and_keeps_scratch(self):
        outcome, left, _ = self.run_group([None])
        self.assertEqual((outcome, left), ("raised", 1))
