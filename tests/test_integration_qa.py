import unittest
from unittest.mock import patch

from team_agents import qa_verify
from team_agents.agent_retry import RetryableAgentError
from team_agents.candidate_store import candidate_digest
from workflows.integration_qa import IntegrationSuite


def suite(entrypoint="loan.py"):
    return IntegrationSuite([{"name": "Restart", "owners": ["draft", "status"], "invocations": [
        {"entrypoint": entrypoint, "args": [operation], "stdin": "", "expected_exit": 0,
         "stdout": [{"match": "equals", "text": result}]}
        for operation, result in [("save", "saved"), ("status", "draft")]
    ]}])


class IntegrationQATests(unittest.TestCase):
    def test_does_not_accept_outside_entrypoint(self):
        with self.assertRaises(RetryableAgentError):
            suite("../loan.py")

    @patch("team_agents.qa_verify.runtime_problem", return_value=None)
    def test_missing_entrypoint_is_a_failed_check(self, _):
        result = suite().run([])
        self.assertEqual(result["verdict"], "CHANGES_REQUIRED")
        self.assertIn("loan.py", result["checks"][0]["reason"])
        self.assertEqual(result["candidate_digest"], candidate_digest([]))

    @patch("team_agents.qa_verify.runtime_problem", return_value="No offline sandbox")
    def test_unsupported_runtime_retains_exact_candidate_identity(self, _):
        files = [{"path": "loan.py", "content": "print('draft')"}]
        result = suite().run(files)
        self.assertEqual(result["verdict"], "NOT_RUN")
        self.assertEqual(result["candidate_digest"], candidate_digest(files))
        self.assertEqual(result["checks"], [])
        changed = [{"path": "loan.py", "content": "print('saved')"}]
        self.assertNotEqual(result["candidate_digest"], suite().run(changed)["candidate_digest"])

    def test_check_runs_on_frozen_candidate_matching_evidence(self):
        files = [{"path": "loan.py", "content": "print('draft')"}]
        digest = candidate_digest(files)

        def runtime(_stop):
            files[0]["content"] = "print('mutated')"

        def run_check(mapping, proposal, root, stop):
            self.assertEqual(candidate_digest(proposal["files"]), digest)
            return "PASS", []

        with patch.object(qa_verify, "runtime_problem", side_effect=runtime), \
                patch.object(qa_verify, "_run_check", side_effect=run_check):
            result = suite().run(files)
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["candidate_digest"], digest)
        self.assertNotEqual(result["candidate_digest"], candidate_digest(files))

    def test_real_sandbox_rejects_missing_persistence_and_verifies_repaired_code(self):
        blocked = qa_verify.runtime_problem()
        if blocked:
            self.skipTest(blocked)
        script = ("import sys\nfrom pathlib import Path\n"
                  "if sys.argv[1] == 'save':\n    {save}\n    print('saved')\n"
                  "else:\n    print(Path('state').read_text())\n")
        check = suite()
        broken = [{"path": "loan.py", "content": script.format(save="pass")}]
        fixed = [{"path": "loan.py", "content":
                  script.format(save="Path('state').write_text('draft')")}]
        self.assertEqual(check.run(broken)["verdict"], "CHANGES_REQUIRED")
        self.assertEqual(check.run(fixed)["verdict"], "PASS")
