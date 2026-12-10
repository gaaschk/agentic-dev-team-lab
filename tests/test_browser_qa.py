import json
import os
from pathlib import Path
from contextlib import nullcontext
from unittest import TestCase, skipUnless
import importlib.util
from unittest.mock import patch

from examples.loan_browser_pilot import BRIEF
from workflows.browser_qa import LoanBrowserSuite
from workflows.feature_crews import run
from workflows.integration_qa import select_suite

FIXTURE = Path(__file__).parent / "fixtures/browser_loan"
PATHS = {"intake": "intake.py", "funding": "funding.py", "servicing": "servicing.py", "web": "app.py"}
FILES = [{"path": file, "content": (FIXTURE / file).read_text()} for file in PATHS.values()]


class BrowserGateTests(TestCase):
    def test_missing_runtime_is_not_a_pass(self):
        suite = select_suite("loan-browser-pilot", None)
        with patch("workflows.browser_qa._docker", return_value=(1, "")):
            result = suite.run(FILES)
        self.assertEqual(result["verdict"], "NOT_RUN")
        self.assertIn("candidate_digest", result)

    @skipUnless(importlib.util.find_spec("flask"), "Flask not installed")
    def test_web_composer_selects_browser_gate_and_reports_missing_runtime(self):
        import webapp
        with (patch.object(webapp, "run_state", {"io": None}),
              patch.object(webapp, "operations_preflight", return_value=None) as preflight,
              patch.object(LoanBrowserSuite, "runtime_problem", return_value="Prepare Chromium.")):
            client = webapp.app.test_client()
            self.assertIn(b"Fictional lending web app (browser checks)", client.get("/").data)
            response = client.post("/start", json={
                "workflow": "feature-crews", "example": "loan-browser-pilot", "autonomous": True})
            self.assertEqual(response.status_code, 409)
            self.assertIn("Prepare Chromium.", response.get_json()["error"])
            self.assertIsNone(webapp.run_state["io"])
            preflight.assert_called_once_with(verify=False)

    def test_required_handoff_repairs_producer_before_dependent_build(self):
        self.simulate(True)

    def test_unresolved_handoff_does_not_ask_owner_or_build_dependents(self):
        self.simulate(False)

    def simulate(self, accept, *, use_browser=False):
        suite = LoanBrowserSuite()
        events, board = [], []
        def decide(_, task, *, stage, **kwargs):
            events.append(stage)
            if stage == "Feature crew staffing":
                result = {"crews": [{"feature": f, "lead": "architect", "critic": "qa",
                                     "builder": "implementer"} for f in PATHS]}
            else:
                feature, phase = stage.split(": ", 1)
                if phase == "design":
                    result = {"interface": "draft interface", "plan": "Build"}
                elif phase == "cross-crew challenge":
                    result = {"findings": []}
                elif phase == "reply and revise":
                    result = {"interface": "draft interface", "plan": "Build", "requests": [],
                              "answers": [], "blockers": []}
                elif phase == "verify funding handoff":
                    result = {"usable": False, "reason": "Funding did not publish opening principal."}
                elif phase == "repair handoff for servicing":
                    self.assertIn("Funding did not publish opening principal.", task)
                    result = {"interface": "Read opening principal from release ledger or return None.",
                              "plan": "Implement funding.opening_principal(db, application_id)"}
                elif phase == "verify funding handoff after repair":
                    self.assertIn("Read opening principal from release ledger", task)
                    result = {"usable": accept, "reason": "Rechecked the producer design."}
                elif phase == "build preview":
                    result = {"files": [{"path": PATHS[feature], "content": (FIXTURE / PATHS[feature]).read_text()}]}
                else:
                    self.fail(stage)
            return json.dumps(result)

        def ask(*_):
            self.fail("A technical handoff must not reach the operator")

        with (nullcontext() if use_browser else
              patch.object(suite, "run", return_value={"verdict": "PASS", "checks": []})):
            if accept:
                result = run(BRIEF, decide=decide, approve=lambda *_: True, integration=suite,
                             emit=lambda *_: None, board=board.append, ask_operator=ask)
                self.assertEqual(result["verification"], "PASS", result["integration_evidence"])
                if use_browser:
                    self.assertEqual(result["integration_evidence"][-1]["checks"][0]["status"], "PASS")
                self.assertLess(events.index("servicing: verify funding handoff after repair"),
                                events.index("servicing: build preview"))
            else:
                with self.assertRaisesRegex(ValueError, "Required crew handoff"):
                    run(BRIEF, decide=decide, approve=lambda *_: True, integration=suite,
                        emit=lambda *_: None, board=board.append, ask_operator=ask)
                self.assertNotIn("servicing: build preview", events)
                self.assertNotIn("web: build preview", events)
                self.assertIn("intake: build preview", events)
        self.assertEqual([item["status"] for item in board],
                         ["open", "revised", "verified" if accept else "reopened"])

    @skipUnless(os.environ.get("LAB_TEST_BROWSER_QA") == "1", "isolated Chromium images not requested")
    def test_real_chromium_exact_candidate_restart(self):
        suite = LoanBrowserSuite()
        self.simulate(True, use_browser=True)
        broken = [{**f, "content": f["content"].replace("VALUES (1, 10000)", "VALUES (1, 9000)")}
                  if f["path"] == "funding.py" else f for f in FILES]
        failed = suite.run(broken)
        self.assertEqual(failed["verdict"], "CHANGES_REQUIRED", failed)
        self.assertIn("staff approval and funding", failed["checks"][0]["reason"])
        self.assertEqual(failed["checks"][0]["owners"], ["funding", "web"])
        from team_agents.candidate_store import candidate_digest
        self.assertNotEqual(candidate_digest(FILES), failed["candidate_digest"])
