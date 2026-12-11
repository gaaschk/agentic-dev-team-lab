import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from team_agents.run_checkpoint import RunCheckpoint
from team_agents.verify_loan_pilot import TARGET, early_verdict, options, restart_marker, verdict, worker_environment


class PilotProofTests(unittest.TestCase):
    def test_explicit_execution_and_bounded_model_budget(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for args in ([], ["--execute", "--max-calls", "91"], ["--execute", "--max-calls", "0"]):
                with self.subTest(args=args), self.assertRaises(SystemExit):
                    options(args)
        self.assertEqual(options(["--execute", "--max-calls", "40"]).max_calls, 40)

    def test_worker_inherits_only_required_router_and_local_settings(self):
        env = worker_environment({
            "SMART_ROUTER_URL": "http://localhost:8001", "LAB_SERVICING_MODEL": "smart-auto",
            "LAB_SLACK_BOT_TOKEN": "unrelated", "LAB_GITHUB_WEBHOOK_SECRET": "unrelated",
            "LAB_SLACK_TRICK_MODEL": "unrelated", "AWS_SECRET_ACCESS_KEY": "unrelated",
            "PYTHONPATH": "/some/other/checkout", "LAB_PROJECT_HISTORY": "/live/history.sqlite3",
        }, "marker")
        self.assertEqual(set(env), {"SMART_ROUTER_URL", "LAB_SERVICING_MODEL",
                                    "LAB_PRIVATE_PROOF_WORKER", "PYTHONDONTWRITEBYTECODE"})
    def test_early_failure_keeps_stage_and_count_without_model_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            (workspace / "source.commit").write_text("1" * 40 + "\n")
            run_id = str(uuid4())
            cp = RunCheckpoint(workspace / "run_checkpoints.sqlite3", run_id)
            cp.complete(cp.reserve("Verified phase", "1" * 64), {"answer": "private fixture"})
            cp.reserve("Intake adoption", "2" * 64)
            result = early_verdict(workspace, {
                "run_id": run_id, "outcome": "failed", "verification": "NOT_RUN",
                "stages": [{"name": "Intake adoption", "status": "failed"}],
                "log": ["private fixture"],
            })
            self.assertFalse(result["passed"])
            self.assertFalse(result["restart_reached"])
            self.assertEqual(result["model_calls"], 2)
            self.assertEqual(result["failed_stages"], ["Intake adoption"])
            self.assertEqual(result["unfinished_attempts"], [{"stage": "Intake adoption", "status": "reserved"}])
            self.assertNotIn("private fixture", str(result))

    def test_browser_pass_alone_does_not_prove_restart_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            (workspace / "source.commit").write_text("1" * 40 + "\n")
            run_id = str(uuid4())
            cp = RunCheckpoint(workspace / "run_checkpoints.sqlite3", run_id)
            cp.reserve(TARGET, "1" * 64)  # An earlier retry is not replay.
            cp.complete(cp.reserve(TARGET, "1" * 64), {"files": []})
            cp.complete(cp.reserve("Funding", "3" * 64), {"files": []})
            post_restart = {"run_id": run_id, "verification": "PASS", "outcome": "completed",
                            "log": [f"[checkpoint] Reused completed reply: {TARGET}"]}
            marker = restart_marker(workspace, run_id)
            candidate = {"evidence": {"verdict": "PASS", "candidate_digest": "2" * 64}}
            good = verdict(workspace, marker, post_restart, candidate)
            self.assertTrue(good["passed"])
            self.assertEqual(good["model_calls"], 3)
            self.assertEqual(good["intake_attempts"], 2)
            self.assertEqual(good["source_commit"], "1" * 40)
            self.assertFalse(verdict(workspace, marker, {**post_restart, "log": []}, candidate)["passed"])
            self.assertFalse(verdict(workspace, marker, post_restart, None)["passed"])
            self.assertFalse(verdict(workspace, {**marker, "run_id": str(uuid4())}, post_restart, candidate)["passed"])
            cp.reserve("Funding", "4" * 64)  # A changed input is legitimate work.
            self.assertTrue(verdict(workspace, marker, post_restart, candidate)["passed"])
            cp.reserve("Funding", "3" * 64)
            bad = verdict(workspace, marker, post_restart, candidate)
            self.assertFalse(bad["passed"])
            self.assertEqual(bad["replayed_completed_stages"], ["Funding"])
