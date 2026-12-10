from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import unittest
from unittest.mock import patch

from team_agents import ops_proposal


REPORT = {
    "summary": "Raise the adaptive deadline ceiling from 360s to 448s.",
    "evidence": {"stage_family": "build", "samples": 20, "p95": 350,
                 "requested": "private-route", "model": "private-model"},
    "patch": "exact patch\n",
    "base_policy_sha256": "a" * 64,
    "verification_command": "fixed crew metrics regression",
}
VERIFIED = {"verified": True, "base_commit": "b" * 40, "policy_sha256": "c" * 64}


class OpsProposalTests(unittest.TestCase):
    @patch.object(ops_proposal, "verify", return_value=VERIFIED)
    def test_draft_is_deterministic_and_separates_body_from_patch(self, verify):
        draft = ops_proposal.pr_draft(REPORT)
        self.assertEqual(draft, ops_proposal.pr_draft(REPORT))
        verify.assert_called_with(REPORT)
        self.assertEqual(draft["patch_sha256"], hashlib.sha256(draft["patch"].encode()).hexdigest())
        self.assertEqual(draft["base_commit"], VERIFIED["base_commit"])
        self.assertEqual(draft["proposed_policy_sha256"], VERIFIED["policy_sha256"])
        self.assertIn("20 verified successful calls", draft["body"])
        self.assertIn("revert the policy commit", draft["body"])
        for private in ("private-route", "private-model", "exact patch"):
            self.assertNotIn(private, draft["body"])

    def test_cli_does_not_emit_a_pr_draft_when_no_change_is_justified(self):
        output = io.StringIO()
        with (patch("sys.argv", ["ops", "--metrics", "ignored", "--stage", "build",
                                  "--route", "smart-auto", "--pr-draft"]),
              patch.object(ops_proposal, "propose", return_value=None),
              patch.object(ops_proposal, "verify") as verify,
              redirect_stdout(output)):
            ops_proposal.main()
        verify.assert_not_called()
        self.assertNotIn("title", json.loads(output.getvalue()))

    def test_cli_verification_failure_emits_no_publishable_draft(self):
        output = io.StringIO()
        with (patch("sys.argv", ["ops", "--metrics", "ignored", "--stage", "build",
                                  "--route", "smart-auto", "--pr-draft"]),
              patch.object(ops_proposal, "propose", return_value=REPORT),
              patch.object(ops_proposal, "verify", side_effect=ValueError("failed")),
              redirect_stdout(output), redirect_stderr(io.StringIO()),
              self.assertRaises(SystemExit) as exit_code):
            ops_proposal.main()
        self.assertEqual(exit_code.exception.code, 2)
        self.assertEqual(output.getvalue(), "")
