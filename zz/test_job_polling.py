"""Regression tests for job 464d741a: one failed status check ended a job that had been queued for 87 minutes, and
the job stayed queued on RunPod. RunPod is faked and time is simulated, so nothing is sent and nothing sleeps."""

import io
import json
import os
import sys
import unittest
import urllib.error
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("RUNPOD_API_KEY", "test-only-not-a-secret")

from src import runpod_serverless as rs  # noqa: E402
from src.user_messages import public_error  # noqa: E402

OK = (200, {"status": "COMPLETED", "output": {}})
QUEUED = (200, {"status": "IN_QUEUE"})
RUNNING = (200, {"status": "IN_PROGRESS"})
ERR500 = (500, {"detail": "internal server error"})


class PollBase(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.logs = []
        self.health = {"workers": {}}
        for name, value in (
            ("_enable_workers_if_paused", mock.Mock(return_value=False)),
            ("get_serverless_health", mock.Mock(side_effect=lambda *_a, **_k: (self.health, None))),
        ):
            p = mock.patch.object(rs, name, value)
            setattr(self, name.strip("_"), p.start())
            self.addCleanup(p.stop)

    def _sleep(self, seconds):
        self.now += seconds

    def poll(self, responses, **kwargs):
        with mock.patch.object(rs, "_inference_request", side_effect=responses):
            return rs.poll_job_until_done(
                "ep", "job", log=self.logs.append, sleep=self._sleep, clock=lambda: self.now, **kwargs
            )

    @staticmethod
    def always(response):
        while True:
            yield response


class StatusFailureTests(PollBase):
    def test_a_single_500_does_not_fail_the_job(self):
        self.assertEqual(self.poll([QUEUED, ERR500, RUNNING, OK])["status"], "COMPLETED")
        self.assertTrue(any("recovered" in line for line in self.logs))

    def test_network_errors_are_retried(self):
        errors = [urllib.error.URLError("down"), TimeoutError("slow"), ConnectionResetError("reset")]
        self.assertEqual(self.poll([RUNNING, *errors, OK])["status"], "COMPLETED")

    def test_a_long_outage_ends_the_wait(self):
        with self.assertRaisesRegex(RuntimeError, "status unavailable"):
            self.poll(self.always(ERR500))
        self.assertLess(self.now, rs.STATUS_OUTAGE_SEC + 60)

    def test_a_404_is_not_retried(self):
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            self.poll([(404, {"detail": "not found"})])


class QueueTests(PollBase):
    def test_queue_stall_ends_at_the_limit_with_a_message_users_can_see(self):
        with self.assertRaises(rs.QueueTimeoutError) as ctx:
            self.poll(self.always(QUEUED))
        self.assertLess(self.now, rs.QUEUE_TIMEOUT_SEC + 2 * rs.QUEUE_CHECK_SEC)
        self.assertEqual(public_error(str(ctx.exception)), str(ctx.exception))
        self.assertGreater(self.enable_workers_if_paused.call_count, 1, "a paused endpoint is re-enabled")

    def test_a_starting_worker_gets_twice_as_long(self):
        self.health = {"workers": {"initializing": 1}}
        with self.assertRaises(rs.QueueTimeoutError):
            self.poll(self.always(QUEUED))
        self.assertGreaterEqual(self.now, 2 * rs.QUEUE_TIMEOUT_SEC)

    def test_a_running_job_is_not_subject_to_the_queue_limit(self):
        with self.assertRaisesRegex(RuntimeError, "timed out after 3000s"):
            self.poll(self.always(RUNNING), max_wait_sec=3000)


class CancelTests(unittest.TestCase):
    def _run(self, error):
        with mock.patch("src.endpoint_capacity.job_lease", return_value=nullcontext()), mock.patch.object(
            rs, "submit_job_when_ready", return_value="job-9"
        ), mock.patch.object(rs, "poll_job_until_done", side_effect=error), mock.patch.object(
            rs, "_inference_request", return_value=(200, {})
        ) as request:
            with self.assertRaises(type(error)):
                rs.submit_and_wait("ep", {}, label="heavy")
        return request

    def test_an_abandoned_job_is_cancelled(self):
        self.assertEqual(self._run(rs.QueueTimeoutError("x")).call_args.args, ("POST", "ep", "/cancel/job-9"))

    def test_a_job_that_already_ended_is_not_cancelled(self):
        self._run(rs.JobEndedError("x")).assert_not_called()

    def test_a_failed_cancel_never_raises(self):
        with mock.patch.object(rs, "_inference_request", side_effect=OSError("down")):
            self.assertFalse(rs.cancel_job("ep", "job", lambda _m: None))


class BalanceTests(unittest.TestCase):
    def _check(self, **account):
        body = io.BytesIO(json.dumps({"data": {"myself": account}}).encode())
        with mock.patch.object(rs.urllib.request, "urlopen", return_value=body):
            rs.ensure_account_has_funds(lambda _m: None)

    def test_funded_account_passes(self):
        self._check(clientBalance=9.98, underBalance=False)

    def test_empty_account_is_blocked_with_a_message_users_can_see(self):
        for account in ({"clientBalance": 0, "underBalance": False}, {"clientBalance": 1, "underBalance": True}):
            with self.assertRaises(rs.InsufficientFundsError) as ctx:
                self._check(**account)
            self.assertEqual(public_error(str(ctx.exception)), str(ctx.exception))

    def test_unavailable_check_does_not_block(self):
        with mock.patch.object(rs.urllib.request, "urlopen", side_effect=OSError("down")):
            rs.ensure_account_has_funds(lambda _m: None)


if __name__ == "__main__":
    unittest.main()
