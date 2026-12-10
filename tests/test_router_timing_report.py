import json
from pathlib import Path
import tempfile
import unittest

from team_agents.router_timing_report import recent_lines, report


REQUEST = "3827922a-ae04-4f27-9c13-7decb417009c"
CREW = ("fixture: response received after 12.3s (request ID: " + REQUEST +
        "; requested model: smart-auto; last upstream provider: openrouter; "
        "model: openrouter/model; status: 200; crew dispatch queue: 0.200s).")


def response(**overrides):
    return "[request_trace] " + json.dumps({
        "event": "upstream_response", "request_id": REQUEST, "provider": "openrouter",
        "model": "openrouter/model", "status": 200, "elapsed_ms": 12100, "attempt_ms": 11000,
        **overrides,
    })


class RouterTimingTests(unittest.TestCase):
    def test_verified_pair_aggregates_without_echoing_log_content(self):
        result = report([CREW, "private prompt"], [response(secret="private prompt")])
        self.assertEqual(result["matched_unambiguous_requests"], 1)
        self.assertEqual(result["router_elapsed_minus_last_attempt"], {"p50_ms": 1100, "p95_ms": 1100})
        self.assertEqual(result["crew_dispatch_queue"]["p95_ms"], 200)
        self.assertNotIn(REQUEST, str(result))
        self.assertNotIn("private prompt", str(result))

    def test_old_model_fallback_and_mismatched_signatures_never_join(self):
        self.assertEqual(report([CREW.replace("last upstream provider:", "provider guessed:")],
                                [response()])["verified_crew_requests"], 0)
        outcome = report([CREW], [response(model="openrouter/other"), response(status=503)])
        self.assertEqual(outcome["unmatched_or_ambiguous_requests"], 1)
        self.assertIsNone(outcome["last_upstream_attempt_transport"])

    def test_duplicates_and_impossible_numbers_are_excluded(self):
        for router in ([response(), response()], [response(attempt_ms=12101)], [response(attempt_ms=True)]):
            self.assertEqual(report([CREW], router)["matched_unambiguous_requests"], 0)
        self.assertEqual(report([CREW, CREW], [response()])["matched_unambiguous_requests"], 0)

    def test_read_stays_in_tail_and_discards_partial_first_line(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "log"
            log.write_bytes(b"long-prefix\nlast-a\nlast-b\n")
            self.assertEqual(list(recent_lines(log, cap=17)), ["last-a", "last-b"])
