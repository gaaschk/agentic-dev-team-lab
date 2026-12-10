import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import plan_release
from team_agents.crew_metrics import CREW_QUEUE_WAIT, CrewMetrics, OBSERVE_CALL, RETENTION_SECONDS, SCHEMA


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "metrics.sqlite3"
        self.now = 5000000
        self.metrics = CrewMetrics(self.db, clock=lambda: self.now)

    def record(self, **changes):
        self.metrics.record({"stage": "funding: build preview", "requested": "smart-auto",
                             "provider": "openrouter", "model": "example/model",
                             "outcome": "response received", "elapsed": 195,
                             "timeout": 240, "input_tokens": 2400, "output_tokens": 150,
                             "cost_usd": .02, **changes})

    def test_cross_run_timeout_estimate_needs_a_stable_stage_and_upstream(self):
        self.assertIsNone(self.metrics.recommend("funding: build preview", "smart-auto", 240))
        self.assertFalse(self.db.exists())
        for _ in range(19):
            self.record()
        self.assertIsNone(self.metrics.recommend("web: build preview", "smart-auto", 240))
        self.record(elapsed=359)
        reopened = CrewMetrics(self.db, clock=lambda: self.now)
        built = reopened.recommend("web: build preview", "smart-auto", 240)
        self.assertEqual(built, {"timeout": 254, "provider": "openrouter", "model": "example/model",
                                 "p95": 195, "samples": 20})
        self.assertIsNone(reopened.recommend("web: design", "smart-auto", 240))
        self.assertIsNone(reopened.recommend("web: build preview", "smart-openai", 240))
        for _ in range(5):
            self.record(provider="bedrock", model="different-model")
        self.assertIsNone(reopened.recommend("web: build preview", "smart-auto", 240))

    def test_local_timeout_is_only_a_bound_and_settings_stay_capped(self):
        for _ in range(20):
            self.record()
        self.record(outcome="router returned HTTP 522", elapsed=350, provider=None, model=None)
        self.assertEqual(self.metrics.recommend("web: build preview", "smart-auto", 240)["timeout"], 254)
        self.record(outcome="request timed out", elapsed=310, provider=None, model=None)
        self.record(outcome="request timed out", elapsed=320, provider="bedrock", model="other")
        self.assertEqual(self.metrics.recommend("web: build preview", "smart-auto", 240)["timeout"], 254)
        self.record(outcome="request timed out", elapsed=310)
        self.assertEqual(self.metrics.recommend("web: build preview", "smart-auto", 240)["timeout"], 360)
        self.now += RETENTION_SECONDS + 1
        self.assertIsNone(self.metrics.recommend("web: build preview", "smart-auto", 240))
        self.record()
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0], 1)

    def test_missing_route_attribution_counts_against_stability(self):
        for _ in range(20):
            self.record()
        for _ in range(2):
            self.record(provider=None, model=None)
        self.assertIsNotNone(self.metrics.recommend("web: build preview", "smart-auto", 240))
        self.record(provider=None, model=None)
        before = self.db.read_bytes()
        self.assertIsNone(self.metrics.recommend("web: build preview", "smart-auto", 240))
        self.assertEqual(self.db.read_bytes(), before)

    def test_ops_proposal_targets_only_validated_policy_and_never_applies_it(self):
        from team_agents.ops_proposal import propose
        from team_agents.recovery_policy import cap_from_text, POLICY_PATH
        installed_policy = POLICY_PATH.read_text(encoding="utf-8")
        baseline = '{\n  "version": 1,\n  "adaptive_timeout_cap_seconds": 360\n}\n'
        self.assertIsNone(propose(self.metrics, "web: build preview", "smart-auto", baseline))
        for _ in range(20):
            self.record(elapsed=350)
        report = propose(self.metrics, "web: build preview", "smart-auto", baseline)
        self.assertEqual(report["evidence"]["timeout"], 448)
        self.assertIn("+++ b/config/crew_recovery.json", report["patch"])
        self.assertIn('+  "adaptive_timeout_cap_seconds": 448', report["patch"])
        self.assertEqual(POLICY_PATH.read_text(encoding="utf-8"), installed_policy)
        with self.assertRaises(ValueError):
            cap_from_text('{"version": 1, "adaptive_timeout_cap_seconds": 601}')

    def test_bounded_worker_setting_can_run_four_independent_crews(self):
        from threading import Barrier
        from team_agents.crew_limits import worker_limit
        from workflows.feature_crews import _parallel

        self.assertEqual(worker_limit({}), 3)
        self.assertEqual(worker_limit({"LAB_CREW_WORKERS": "1"}), 1)
        for value in ("0", "7", " 4", "", "all"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "between 1 and 6"):
                worker_limit({"LAB_CREW_WORKERS": value})
        workers = worker_limit({"LAB_CREW_WORKERS": "4"})
        rendezvous = Barrier(4, timeout=4)

        def action(name):
            rendezvous.wait()
            return name.upper()

        self.assertEqual(_parallel(["a", "b", "c", "d"], action, workers=workers),
                         {"a": "A", "b": "B", "c": "C", "d": "D"})

    def test_dispatch_wait_is_measured_at_worker_start_and_scoped(self):
        from workflows.feature_crews import _submit_crew

        executor = Mock()
        with patch("workflows.feature_crews.monotonic", side_effect=(1.0, 1.625)):
            _submit_crew(executor, CREW_QUEUE_WAIT.get)
            self.assertIsNone(CREW_QUEUE_WAIT.get())
            self.assertEqual(executor.submit.call_args.args[0](), .625)
            self.assertIsNone(CREW_QUEUE_WAIT.get())

    def test_legacy_metrics_keep_old_rows_without_fabricating_queue_wait(self):
        legacy = SCHEMA.replace(", queue_wait REAL", "")
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute(legacy)
            db.execute("""INSERT INTO model_calls
                (observed_at, stage, requested, outcome, elapsed, timeout)
                VALUES (?, 'build', 'smart-auto', 'response received', 195, 240)""", (self.now,))
        self.assertIsNone(self.metrics.recommend("web: build preview", "smart-auto", 240))
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertNotIn("queue_wait", [row[1] for row in db.execute("PRAGMA table_info(model_calls)")])
        self.record(queue_wait=.625)
        self.record()
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT elapsed, queue_wait FROM model_calls ORDER BY id").fetchall(),
                             [(195, None), (195, .625), (195, None)])

    def test_timing_report_separates_censored_cost_and_dispatch_from_success(self):
        self.record(elapsed=12, queue_wait=.5, cost_usd=.02)
        self.record(elapsed=20, queue_wait=None, cost_usd=None)
        self.record(elapsed=40, queue_wait=1, outcome="router returned HTTP 504", cost_usd=None)
        self.record(elapsed=240, outcome="request timed out", provider=None, model=None, cost_usd=None)
        self.record(elapsed=5, outcome="arbitrary private error message", requested="unsafe route with whitespace",
                    provider=None, model=None, cost_usd=.9)
        as_recorded = self.db.read_bytes()
        result = self.metrics.timing_report(days=7, groups=10)
        self.assertEqual(result["attempts"], 5)
        self.assertIsNone(result["provider_inference_seconds"])
        verified = result["groups"][0]
        self.assertEqual(verified["timeouts"], 1)
        self.assertEqual(verified["successful_router_round_trip_s"], {"samples": 2, "p50": 12, "p95": 20})
        self.assertEqual(verified["local_dispatch_wait_s"], {"samples": 2, "p50": .5, "p95": 1})
        self.assertEqual((verified["known_cost_usd"], verified["cost_samples"]), (.02, 1))
        self.assertNotIn("arbitrary private error", str(result))
        self.assertNotIn("unsafe route", str(result))
        self.assertEqual(as_recorded, self.db.read_bytes())
        self.now += RETENTION_SECONDS
        self.assertEqual(self.metrics.timing_report()["attempts"], 0)

    def test_legacy_timing_report_does_not_guess_or_migrate(self):
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute(SCHEMA.replace(", queue_wait REAL", ""))
            db.execute("""INSERT INTO model_calls
                (observed_at, stage, requested, outcome, elapsed, timeout)
                VALUES (?, 'build', 'smart-auto', 'response received', 18, 240)""", (self.now,))
        before = self.db.read_bytes()
        data = self.metrics.timing_report()["groups"][0]
        self.assertEqual(data["local_dispatch_wait_s"], {"samples": 0, "p50": None, "p95": None})
        self.assertIsNone(data["known_cost_usd"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_transport_observes_final_route_and_usage_without_content(self):
        def upstream(request, **_):
            response = io.StringIO(json.dumps({
                "choices": [{"message": {"content": "ANSWER"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 9, "cost": .001},
            }))
            response.headers = {"X-Request-ID": request.get_header("X-request-id"),
                                "X-Smart-Router-Memory": "off", "X-Routed-Model": "initial",
                                "X-Smart-Router-Upstream-Provider": "openrouter",
                                "X-Smart-Router-Upstream-Model": "verified/final",
                                "X-Smart-Router-Upstream-Status": "200"}
            return response

        observed = Mock()
        handle = OBSERVE_CALL.set(observed)
        timing = CREW_QUEUE_WAIT.set(.625)
        try:
            with (patch.dict(os.environ, {"SMART_ROUTER_URL": "https://example.test",
                                         "SMART_ROUTER_API_KEY": "KEY"}),
                  patch.object(plan_release, "build_opener", return_value=Mock(open=upstream)),
                  contextlib.redirect_stderr(io.StringIO())):
                self.assertEqual(plan_release.ask_role("ROLE", "SECRET PROMPT", model="smart-auto"), "ANSWER")
        finally:
            OBSERVE_CALL.reset(handle)
            CREW_QUEUE_WAIT.reset(timing)
        event = observed.call_args.args[0]
        self.assertEqual((event["provider"], event["model"], event["input_tokens"],
                          event["output_tokens"], event["cost_usd"], event["queue_wait"]),
                         ("openrouter", "verified/final", 20, 9, .001, .625))
        self.assertNotIn("SECRET PROMPT", repr(event))
        self.assertNotIn("ANSWER", repr(event))

