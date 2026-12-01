import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import plan_release
from examples.loan_crew_pilot import CHECKS
from team_agents.qa_verify import runtime_problem
from workflows.integration_qa import IntegrationSuite


COMMANDS = """
command, identifier, *_ = sys.argv[1:]
records = load()
if command == 'draft':
    identifier = str(len(records) + 1)
    records[identifier] = 'DRAFT'
    save(records)
    print('DRAFT', identifier)
elif identifier not in records:
    print('NOT_FOUND', identifier)
    raise SystemExit(2)
elif command == 'status':
    print(records[identifier], identifier)
elif records[identifier] == 'SUBMITTED':
    print('ALREADY_SUBMITTED', identifier)
else:
    records[identifier] = 'SUBMITTED'
    save(records)
    print('SUBMITTED', identifier)
"""

JSON = """
import json, sys
from pathlib import Path
state = Path('state.json')
def load():
    return json.loads(state.read_text()) if state.exists() else {}
def save(records):
    state.write_text(json.dumps(records))
"""

CSV = """
import csv, sys
from pathlib import Path
state = Path('state.csv')
def load():
    if not state.exists():
        return {}
    with state.open(newline='') as f:
        return dict(csv.reader(f))
def save(records):
    with state.open('w', newline='') as f:
        csv.writer(f).writerows(records.items())
"""


class LoanCrewPilotTests(unittest.TestCase):
    def test_cli_selects_the_bundled_suite_and_only_uses_it_in_feature_mode(self):
        argv = ["plan_release.py", "--feature-crews", "--example", "loan-crew-pilot"]
        result = {"verification": "PASS"}
        with patch.object(sys, "argv", argv), patch.object(
                plan_release, "run_feature_crews", return_value=result) as run, redirect_stdout(io.StringIO()):
            plan_release.main()
        self.assertEqual(run.call_args.kwargs["integration"].owners,
                         {"draft", "submit", "status", "cli"})
        self.assertIn("No real applicants", run.call_args.args[0])
        with patch.object(sys, "argv", [argv[0], *argv[2:]]), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as stopped:
                plan_release.main()
        self.assertEqual(stopped.exception.code, 2)

    def test_sandbox_checks_accept_distinct_correct_storage_implementations(self):
        blocked = runtime_problem()
        if blocked:
            self.skipTest(blocked)
        suite = IntegrationSuite(CHECKS)

        def measure(code):
            result = suite.run([{"path": "loan.py", "content": code}])
            return result["verdict"], {c["name"] for c in result["checks"] if c["status"] == "FAIL"}

        for store in (JSON, CSV):
            self.assertEqual(measure(store + COMMANDS), ("PASS", set()))

        mutations = [
            (JSON + COMMANDS.replace("print('ALREADY_SUBMITTED', identifier)",
                                     "print('SUBMITTED', identifier)"),
             "Replay is idempotent across restarts"),
            (JSON + COMMANDS.replace("records[identifier] == 'SUBMITTED'",
                                     "'SUBMITTED' in records.values()"),
             "Submission is scoped to its own application"),
            (JSON + COMMANDS.replace("    save(records)\n    print('DRAFT'",
                                     "    print('DRAFT'", 1),
             "Draft is visible after restart"),
        ]
        for code, expected_failure in mutations:
            with self.subTest(check=expected_failure):
                verdict, failures = measure(code)
                self.assertEqual(verdict, "CHANGES_REQUIRED")
                self.assertIn(expected_failure, failures)
