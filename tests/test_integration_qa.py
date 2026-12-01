import unittest
from unittest.mock import patch

from team_agents import qa_verify
from team_agents.agent_retry import RetryableAgentError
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
