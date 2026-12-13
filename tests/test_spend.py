import contextlib
import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import plan_release
from team_agents.agent_retry import EmptyModelResponse, RetryableAgentError
from team_agents.run_checkpoint import RunCheckpoint
from team_agents.spend import (DEFAULT_LIMIT_USD, SPEND_METER, SpendLimitReached, SpendMeter, metered,
                               spend_limit)

ENV = {"SMART_ROUTER_URL": "https://example.invalid", "SMART_ROUTER_API_KEY": "test"}


class Reply(io.StringIO):
    def __init__(self, request, usage, content="Answer"):
        body = {"choices": [{"message": {"content": content}}]}
        if usage is not None:
            body["usage"] = usage
        super().__init__(json.dumps(body))
        self.headers = {"X-Smart-Router-Memory": "off", "X-Request-ID": request.get_header("X-request-id")}


class SpendLimitTests(unittest.TestCase):
    def test_limit_setting(self):
        self.assertEqual(spend_limit({}), DEFAULT_LIMIT_USD)
        self.assertEqual(spend_limit({"LAB_RUN_SPEND_LIMIT_USD": "  "}), DEFAULT_LIMIT_USD)
        self.assertEqual(spend_limit({"LAB_RUN_SPEND_LIMIT_USD": "2.5"}), 2.5)
        self.assertIsNone(spend_limit({"LAB_RUN_SPEND_LIMIT_USD": "OFF"}))
        for bad in ("0", "-1", "nan", "inf", "five"):
            with self.assertRaisesRegex(ValueError, "positive dollar amount"):
                spend_limit({"LAB_RUN_SPEND_LIMIT_USD": bad})

    def test_meter_refuses_the_next_call_once_the_limit_is_reached(self):
        added = []
        meter = SpendMeter(1.0, on_add=added.append)
        meter.check("Plan")
        meter.add(0.6)
        meter.add(None)
        meter.check("Design")
        meter.add(0.5)
        with self.assertRaises(SpendLimitReached) as stop:
            meter.check("Review")
        message = str(stop.exception)
        for part in ("Review: spend limit reached", "$1.10 of $1.00", "1 call reported no cost",
                     "LAB_RUN_SPEND_LIMIT_USD"):
            self.assertIn(part, message)
        self.assertNotIsInstance(stop.exception, RetryableAgentError)  # never retried
        self.assertEqual(added, [0.6, None, 0.5])
        self.assertIn("$1.10 (limit $1.00; 1 call reported no cost)", meter.summary())

    def test_no_limit_only_counts(self):
        meter = SpendMeter(None)
        meter.add(500.0)
        meter.check()
        self.assertIn("no limit", meter.summary())

    def test_metered_transport_sets_the_meter_in_worker_threads(self):
        meter = SpendMeter(5.0)
        seen = []

        def ask(*_, **__):
            seen.append(SPEND_METER.get())
            return "ok"

        wrapped = metered(ask, meter)
        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(lambda _: wrapped(), range(3))), ["ok"] * 3)
        self.assertEqual(seen, [meter] * 3)
        self.assertIsNone(SPEND_METER.get())
        self.assertIs(metered(ask, None), ask)

    def test_transport_adds_reported_cost_and_stops_before_sending(self):
        meter = SpendMeter(0.05)
        usages = iter([{"cost": 0.03}, None, {"cost": 0.04}])
        with patch.dict("os.environ", ENV), patch.object(plan_release, "build_opener") as build:
            build.return_value.open.side_effect = lambda request, timeout: Reply(request, next(usages))
            ask = metered(plan_release.ask_role, meter)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ask("Role", "Goal", stage="Plan"), "Answer")
                self.assertEqual(ask("Role", "Goal", stage="Design"), "Answer")
                self.assertEqual(ask("Role", "Goal", stage="QA"), "Answer")
                with self.assertRaisesRegex(SpendLimitReached, "Review: spend limit reached"):
                    ask("Role", "Goal", stage="Review")
            self.assertEqual(build.return_value.open.call_count, 3)  # the refused call never left
        self.assertAlmostEqual(meter.spent, 0.07)
        self.assertEqual(meter.unknown, 1)

    def test_charged_empty_response_counts_before_a_retry_can_leave(self):
        meter = SpendMeter(0.05)
        with patch.dict("os.environ", ENV), patch.object(plan_release, "build_opener") as build:
            build.return_value.open.side_effect = lambda request, timeout: Reply(request, {"cost": 0.05}, " ")
            ask = metered(plan_release.ask_role, meter)
            with self.assertRaises(EmptyModelResponse):
                ask("Role", "Goal", stage="Design")
            with self.assertRaises(SpendLimitReached):
                ask("Role", "Goal", stage="Design retry")
            self.assertEqual(build.return_value.open.call_count, 1)
        self.assertEqual(meter.spent, 0.05)
        self.assertEqual(meter.unknown, 0)

    def test_transport_without_a_meter_is_unchanged(self):
        with patch.dict("os.environ", ENV), patch.object(plan_release, "build_opener") as build:
            build.return_value.open.side_effect = lambda request, timeout: Reply(request, {"cost": 99})
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(plan_release.ask_role("Role", "Goal"), "Answer")

    def test_concurrent_adds_are_not_lost(self):
        meter = SpendMeter(None)
        threads = [threading.Thread(target=lambda: [meter.add(0.01) for _ in range(100)]) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertAlmostEqual(meter.spent, 4.0)


class CheckpointSpendTests(unittest.TestCase):
    def test_spend_survives_resume_and_carries_into_recovery(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "run_checkpoints.sqlite3"
            parent_id = str(uuid4())
            parent = RunCheckpoint(path, parent_id)
            self.assertEqual(parent.spend(), (0.0, 0))  # no store yet
            reservation = parent.reserve("Plan", "key")
            parent.complete(reservation, {"ok": True})
            parent.add_spend(0.25)
            parent.add_spend(None)
            parent.add_spend(0.5)
            self.assertEqual(RunCheckpoint(path, parent_id).spend(), (0.75, 1))

            child_id = str(uuid4())
            parent.seed_recovery(child_id, retry_stage=lambda stage: False)
            child = RunCheckpoint(path, child_id)
            self.assertEqual(child.spend(), (0.75, 1))
            child.add_spend(0.1)
            self.assertAlmostEqual(child.spend()[0], 0.85)
            self.assertEqual(parent.spend(), (0.75, 1))  # the original is unchanged

    def test_older_store_without_spend_table_reports_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            checkpoint = RunCheckpoint(Path(root) / "store.sqlite3", str(uuid4()))
            checkpoint.reserve("Plan", "key")
            self.assertEqual(checkpoint.spend(), (0.0, 0))


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(__import__("importlib").util.find_spec("flask"), "Flask not installed")
class WebSpendMeterTests(unittest.TestCase):
    def test_recorded_feature_crews_run_resumes_its_spend(self):
        import webapp
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as root:
            run_id = str(uuid4())
            checkpoint = RunCheckpoint(Path(root) / "run_checkpoints.sqlite3", run_id)
            checkpoint.add_spend(1.5)
            log = []
            io_ = SimpleNamespace(run_id=run_id, emit=log.append)
            with patch.object(webapp, "run_checkpoint", return_value=checkpoint), \
                 patch.dict("os.environ", {"LAB_RUN_SPEND_LIMIT_USD": "2"}):
                meter = webapp.run_spend_meter(io_, "feature-crews", True)
                self.assertEqual((meter.limit, meter.spent), (2.0, 1.5))
                meter.add(0.75)
                self.assertEqual(checkpoint.spend(), (2.25, 0))
                with self.assertRaises(SpendLimitReached):
                    meter.check("Build")
                self.assertTrue(any("$1.50" in line for line in log))
                # Unrecorded and sequential runs start from zero and keep nothing.
                fresh = webapp.run_spend_meter(io_, "release", True)
                self.assertEqual((fresh.spent, fresh.on_add), (0.0, None))
