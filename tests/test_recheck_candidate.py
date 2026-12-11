from pathlib import Path
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from team_agents.candidate_store import CandidateStore, candidate_digest
from team_agents.project_history import ProjectHistory
from team_agents.recheck_candidate import recheck
from workflows.browser_qa import LoanBrowserSuite


class RecheckCandidateTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "history.sqlite3"
        self.history = ProjectHistory(self.path)
        self.run_id = self.history.start(
            "Fictional QA fixture", "", workflow="feature-crews", example="loan-browser-pilot")
        self.history.update(self.run_id, "failed")
        self.files = [{"path": "README.md", "content": "Fictional fixture."}]
        self.store = CandidateStore(self.path.parent / "candidates")

    def archive(self, suite_digest=None, verdict="CHANGES_REQUIRED"):
        self.store.save(self.run_id, self.files, {
            "verdict": verdict,
            "candidate_digest": candidate_digest(self.files),
            "suite_digest": suite_digest or LoanBrowserSuite().digest,
        })

    def test_command_rechecks_exact_archive_and_preserves_history(self):
        self.archive()
        record_path, = self.store.root.glob("*.json")
        original = (self.path.read_bytes(), record_path.read_bytes())
        process = subprocess.run(
            [sys.executable, "-B", "-m", "team_agents.recheck_candidate", self.run_id,
             "--history", str(self.path)], capture_output=True, text=True, check=False,
        )
        self.assertEqual(process.returncode, 1, process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(result["candidate_digest"], candidate_digest(self.files))
        self.assertEqual(result["archived_verdict"], "CHANGES_REQUIRED")
        self.assertEqual(result["recheck_verdict"], "CHANGES_REQUIRED")
        self.assertEqual(result["checks"][0]["status"], "FAIL")
        self.assertFalse(result["published"])
        self.assertEqual((self.path.read_bytes(), record_path.read_bytes()), original)

    def test_passing_recheck_does_not_promote_or_change_archive(self):
        self.archive(verdict="NOT_RUN")
        prior = self.store.load(self.run_id)
        with patch.object(LoanBrowserSuite, "run", return_value={
                "verdict": "PASS", "candidate_digest": prior["candidate_digest"],
                "suite_digest": LoanBrowserSuite().digest, "checks": [
                    {"name": "Lifecycle", "status": "PASS", "reason": "fixture"}]}) as run:
            result = recheck(self.path, self.run_id)
        run.assert_called_once_with(self.files)
        self.assertEqual(result["recheck_verdict"], "PASS")
        self.assertEqual(result["archived_verdict"], "NOT_RUN")
        self.assertEqual(self.history.get(self.run_id)["status"], "failed")
        self.assertEqual(self.store.load(self.run_id), prior)

    def test_changed_suite_is_rejected_before_running(self):
        self.archive(suite_digest="different")
        with patch.object(LoanBrowserSuite, "run") as run:
            with self.assertRaisesRegex(ValueError, "missing or has changed"):
                recheck(self.path, self.run_id)
        run.assert_not_called()

    def test_rejected_or_missing_archive_is_not_rechecked(self):
        with self.assertRaisesRegex(ValueError, "did not retain"):
            recheck(self.path, self.run_id)
        self.archive()
        self.history.update(self.run_id, "rejected")
        with self.assertRaisesRegex(ValueError, "archived failed"):
            recheck(self.path, self.run_id)

    def test_mismatched_new_evidence_is_rejected(self):
        self.archive()
        with patch.object(LoanBrowserSuite, "run", return_value={"verdict": "PASS"}):
            with self.assertRaisesRegex(ValueError, "did not match"):
                recheck(self.path, self.run_id)
