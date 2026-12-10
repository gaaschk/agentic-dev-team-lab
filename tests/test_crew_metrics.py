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
from team_agents.crew_metrics import CrewMetrics, OBSERVE_CALL, RETENTION_SECONDS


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
        self.assertEqual(self.metrics.recommend("web: build preview", "smart-auto", 240)["timeout"], 360)
        self.now += RETENTION_SECONDS + 1
        self.assertIsNone(self.metrics.recommend("web: build preview", "smart-auto", 240))
        self.record()
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0], 1)

    def test_ops_proposal_targets_only_validated_policy_and_never_applies_it(self):
        from team_agents.ops_proposal import propose
        from team_agents.recovery_policy import cap_from_text, POLICY_PATH
        baseline = POLICY_PATH.read_text(encoding="utf-8")
        self.assertIsNone(propose(self.metrics, "web: build preview", "smart-auto", baseline))
        for _ in range(20):
            self.record(elapsed=350)
        report = propose(self.metrics, "web: build preview", "smart-auto", baseline)
        self.assertEqual(report["evidence"]["timeout"], 448)
        self.assertIn("+++ b/config/crew_recovery.json", report["patch"])
        self.assertIn('+  "adaptive_timeout_cap_seconds": 448', report["patch"])
        self.assertEqual(POLICY_PATH.read_text(encoding="utf-8"), baseline)
        with self.assertRaises(ValueError):
            cap_from_text('{"version": 1, "adaptive_timeout_cap_seconds": 601}')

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
        try:
            with (patch.dict(os.environ, {"SMART_ROUTER_URL": "https://example.test",
                                         "SMART_ROUTER_API_KEY": "KEY"}),
                  patch.object(plan_release, "build_opener", return_value=Mock(open=upstream)),
                  contextlib.redirect_stderr(io.StringIO())):
                self.assertEqual(plan_release.ask_role("ROLE", "SECRET PROMPT", model="smart-auto"), "ANSWER")
        finally:
            OBSERVE_CALL.reset(handle)
        event = observed.call_args.args[0]
        self.assertEqual((event["provider"], event["model"], event["input_tokens"],
                          event["output_tokens"], event["cost_usd"]),
                         ("openrouter", "verified/final", 20, 9, .001))
        self.assertNotIn("SECRET PROMPT", repr(event))
        self.assertNotIn("ANSWER", repr(event))

