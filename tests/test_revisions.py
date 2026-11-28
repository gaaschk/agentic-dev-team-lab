from unittest import TestCase

from team_agents.agent_retry import AgentRetry, RunStopped
from workflows.revisions import run_delivery
from workflows.runner import Approval, Step


class RevisionTests(TestCase):
    def setUp(self):
        self.trace = []
        self.controls = dict(retry=AgentRetry(), prompt=lambda _: "y",
                             emit=lambda _: None)

    def nodes(self, review):
        def plan(_, goal):
            self.trace.append("plan")
            return goal

        def implement(_, approved, *feedback):
            self.trace.append("implement")
            self.feedback = feedback
            return {"files": ["revised" if feedback else "initial"]}

        def finish(_, verdict):
            self.trace.append("finish")
            return verdict

        return (
            Step("Plan", ("goal",), "plan", plan),
            Approval("plan", "approved", "Approve?", "Rejected."),
            Step("Implement", ("approved",), "proposal", implement, job="implement"),
            Step("Review", ("proposal",), "review", review, kind="check"),
            Step("Finish", ("review",), "final", finish),
        )

    def test_reviser_gets_exact_failed_candidate_and_keeps_approved_plan(self):
        def review(_, proposal):
            self.trace.append("review")
            return {"verdict": "PASS" if proposal["files"] == ["revised"] else "CHANGES_REQUIRED"}

        result = run_delivery(self.nodes(review), {"goal": "brief"}, revise=lambda _: None,
                              **self.controls)
        self.assertEqual(self.trace, ["plan", "implement", "review", "implement", "review", "finish"])
        self.assertEqual(result["final"]["verdict"], "PASS")
        self.assertEqual(self.feedback[0]["review_feedback"]["rejected_proposal"],
                         {"files": ["initial"]})

    def test_stop_at_revision_never_runs_again(self):
        def stop(_):
            raise RunStopped("Stop.")

        review = lambda *_: {"verdict": "CHANGES_REQUIRED"}
        with self.assertRaises(RunStopped):
            run_delivery(self.nodes(review), {"goal": "brief"}, revise=stop, **self.controls)
        self.assertEqual(self.trace, ["plan", "implement"])

    def test_policy_stop_never_reaches_revision(self):
        def review(*_):
            raise SystemExit("Policy blocked the proposal.")

        with self.assertRaisesRegex(SystemExit, "Policy blocked"):
            run_delivery(self.nodes(review), {"goal": "brief"},
                         revise=lambda _: self.fail("must not revise past a policy block"),
                         **self.controls)
