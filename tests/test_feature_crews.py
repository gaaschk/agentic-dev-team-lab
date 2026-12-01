import json
from threading import Barrier
from unittest.mock import Mock
import unittest

from workflows.feature_crews import run


class FeatureCrewTests(unittest.TestCase):
    def simulate(self, *, overlap=False, cycle=False, ignore=False, reject=False,
                 integration=None, foreign_repair=False, invalid_target=0, invalid_design=0):
        design_barrier = Barrier(2)
        build_barrier = Barrier(2)
        events = []
        features = [
            {"id": f, "title": f, "acceptance": [f"{f} works"], "depends_on": deps}
            for f, deps in (("draft", ["submit"] if cycle else []), ("status", []),
                            ("submit", ["draft", "status"]))
        ]

        def decide(_, task, *, stage, **kwargs):
            payload = json.loads(task.rsplit("\n", 1)[-1])
            events.append(stage)
            if stage == "Product backlog":
                result = {"epics": [{"title": "Fictional loans", "features": features}]}
            elif stage == "Feature crew staffing":
                result = {"crews": [{"feature": f["id"], "lead": "architect", "critic": "qa",
                                     "builder": "implementer"} for f in features]}
            else:
                feature, phase = stage.split(": ", 1)
                if phase == "design":
                    if feature != "submit":
                        design_barrier.wait(timeout=3)
                    if feature == "submit" and invalid_design:
                        attempts = events.count(stage)
                        self.assertIn("at most 2000 characters", _)
                        if attempts == 2:
                            self.assertEqual(payload["prior_validation_error"],
                                             "artifact.plan has 2001 characters; limit is 2000.")
                        if attempts <= invalid_design:
                            return json.dumps({"interface": "initial interface", "plan": "x" * 2001})
                    result = {"interface": "initial interface", "plan": f"Build {feature}"}
                elif phase == "cross-crew challenge":
                    self.assertEqual(set(payload["designs"]), {"draft", "status", "submit"})
                    schema = kwargs["response_format"]["json_schema"]["schema"]
                    allowed = schema["properties"]["findings"]["items"]["properties"]["target"]["enum"]
                    self.assertEqual(set(allowed), {"draft", "status", "submit"})
                    target = "draft"
                    if feature == "submit":
                        attempt = events.count(stage)
                        if attempt == 2:
                            self.assertIn("Draft ID Allocation", payload["prior_validation_error"])
                        if attempt <= invalid_target:
                            target = "Draft ID Allocation"
                    result = {"findings": [{"target": target, "concern": "Return the draft ID"}]
                              if feature == "submit" else []}
                elif phase == "reply and revise":
                    if feature == "draft":
                        self.assertEqual(payload["inbox"][0]["from_feature"], "submit")
                    result = {"interface": "revised interface", "plan": f"Revise {feature}",
                              "answers": [{"finding_id": m["finding_id"], "answer": "Fixed"}
                                          for m in payload["inbox"]] if not ignore else [],
                              "blockers": []}
                elif phase == "integration repair":
                    self.assertEqual(feature, "submit")
                    self.assertEqual(payload["failures"][0]["name"], "restart")
                    result = {"files": [{"path": "draft.py" if foreign_repair else "submit.py",
                                         "content": "print('repaired')"}]}
                else:
                    self.assertEqual(phase, "build preview")
                    self.assertEqual(payload["designs"]["draft"]["interface"], "revised interface")
                    if feature == "submit":
                        self.assertEqual(set(payload["dependency_files"]), {"draft", "status"})
                    else:
                        build_barrier.wait(timeout=3)
                    result = {"files": [{"path": "draft.py" if overlap else f"{feature}.py",
                                         "content": "pass"}]}
            return json.dumps(result)

        answers = iter([True, not reject])
        return run("Create a fictional loan application", decide=decide,
                   approve=lambda _: next(answers), emit=lambda _: None,
                   integration=integration), events

    def test_parallel_collaboration_then_dependency_order(self):
        result, events = self.simulate()
        self.assertEqual(result["collaboration"]["waves"], [["draft", "status"], ["submit"]])
        self.assertEqual(result["verification"], "NOT_RUN")
        self.assertEqual(len(result["implementation_preview"]["files"]), 3)
        self.assertLess(events.index("status: build preview"), events.index("submit: build preview"))

    def test_refuses_dependency_cycle(self):
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.simulate(cycle=True)

    def test_refuses_unanswered_cross_crew_challenge(self):
        with self.assertRaisesRegex(ValueError, "every challenge"):
            self.simulate(ignore=True)

    def test_refuses_overlapping_file_ownership(self):
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            self.simulate(overlap=True)

    def test_rejected_design_never_runs_builders(self):
        result, events = self.simulate(reject=True)
        self.assertIsNone(result)
        self.assertFalse(any("build preview" in stage for stage in events))


    def test_failed_check_sends_observations_to_owner_and_rechecks_merged_candidate(self):
        suite = Mock(owners={"submit"})
        suite.run.side_effect = [
            {"verdict": "CHANGES_REQUIRED",
             "checks": [{"name": "restart", "status": "FAIL", "owners": ["submit"]}]},
            {"verdict": "PASS", "checks": [{"name": "restart", "status": "PASS"}]},
        ]
        result, events = self.simulate(integration=suite)
        self.assertEqual(result["verification"], "PASS")
        self.assertEqual(len(result["integration_evidence"]), 2)
        self.assertEqual([s for s in events if "integration repair" in s],
                         ["submit: integration repair"])
        first, second = [call.args[0] for call in suite.run.call_args_list]
        self.assertIn({"path": "submit.py", "content": "pass"}, first)
        self.assertIn({"path": "submit.py", "content": "print('repaired')"}, second)
        self.assertIn({"path": "draft.py", "content": "pass"}, second)

    def test_repair_cannot_write_another_crews_path(self):
        suite = Mock(owners={"submit"})
        suite.run.return_value = {"verdict": "CHANGES_REQUIRED",
            "checks": [{"name": "restart", "status": "FAIL", "owners": ["submit"]}]}
        with self.assertRaisesRegex(ValueError, "changed file ownership"):
            self.simulate(integration=suite, foreign_repair=True)
        suite.run.assert_called_once()

    def test_unavailable_integration_runtime_does_not_trigger_repairs_or_pass(self):
        suite = Mock(owners={"submit"})
        suite.run.return_value = {"verdict": "NOT_RUN", "checks": []}
        result, events = self.simulate(integration=suite)
        self.assertEqual(result["verification"], "NOT_RUN")
        self.assertFalse(any("integration repair" in s for s in events))
        suite.run.assert_called_once()


    def test_wrong_challenge_target_retries_only_that_critic_before_building(self):
        result, events = self.simulate(invalid_target=1)
        self.assertEqual(events.count("submit: cross-crew challenge"), 2)
        self.assertEqual(events.count("draft: cross-crew challenge"), 1)
        self.assertEqual(events.count("status: cross-crew challenge"), 1)
        self.assertEqual(result["collaboration"]["critiques"]["submit"]["findings"][0]["target"], "draft")

    def test_still_invalid_target_fails_after_one_correction(self):
        with self.assertRaisesRegex(ValueError, "Draft ID Allocation"):
            self.simulate(invalid_target=2)


    def test_oversized_design_gets_one_targeted_correction_with_field_and_limit(self):
        result, events = self.simulate(invalid_design=1)
        self.assertEqual(events.count("submit: design"), 2)
        for peer in ("draft", "status"):
            self.assertEqual(events.count(f"{peer}: design"), 1)
        self.assertEqual(result["collaboration"]["initial_designs"]["submit"]["plan"], "Build submit")

    def test_second_oversized_design_reports_the_failing_field(self):
        with self.assertRaisesRegex(ValueError, r"artifact\.plan has 2001 characters"):
            self.simulate(invalid_design=2)
