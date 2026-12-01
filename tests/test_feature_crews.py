import json
from threading import Barrier
from unittest.mock import Mock
import unittest

from workflows.feature_crews import run


class FeatureCrewTests(unittest.TestCase):
    def simulate(self, *, overlap=False, cycle=False, ignore=False, reject=False,
                 integration=None, foreign_repair=False, invalid_target=0, invalid_design=0,
                 long_design=False, conflict=False, unresolved=False, peer_rounds=0, progressive=False):
        design_barrier = Barrier(2)
        build_barrier = Barrier(2)
        events = []
        decision = "draft owns loan_store.py and publishes update_status(path, app_id, status)"
        need = {"target": "draft", "concern": "Publish a status writer in the storage API"}
        needs = [need] + ([{"target": "draft", "concern": f"Specify {detail}"}
                            for detail in ("path ownership", "return type", "error behavior")]
                           if progressive else [])
        long_plan = "Design and integration details. " * 85
        long_interface = "Public types, calls, and errors. " * 90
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
            elif stage == "Reconcile shared contract":
                if peer_rounds:
                    self.assertEqual(payload["crew_replies"]["submit"]["requests"], [need])
                else:
                    self.assertIn("no status writer", payload["crew_replies"]["submit"]["blockers"][0])
                result = {"decisions": [decision], "blockers": []}
            else:
                feature, phase = stage.split(": ", 1)
                if phase == "design":
                    if feature != "submit":
                        design_barrier.wait(timeout=3)
                    if feature == "submit" and invalid_design:
                        attempts = events.count(stage)
                        self.assertIn("plan: 8000", _)
                        if attempts == 2:
                            self.assertEqual(payload["prior_validation_error"],
                                             "artifact.plan has 8001 characters; limit is 8000.")
                        if attempts <= invalid_design:
                            return json.dumps({"interface": "initial interface", "plan": "x" * 8001})
                    result = {"interface": "initial interface", "plan": f"Build {feature}"}
                    if long_design and feature == "submit":
                        result = {"interface": long_interface, "plan": long_plan}
                elif phase == "cross-crew challenge":
                    if long_design:
                        self.assertEqual(payload["designs"]["submit"],
                                         {"interface": long_interface, "plan": long_plan})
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
                              "blockers": [], "requests": []}
                    if long_design and feature == "submit":
                        result.update(interface=long_interface, plan=long_plan)
                    if conflict and feature == "submit":
                        result["blockers"] = ["Draft exposes no status writer; Submit may not own storage."]
                    if peer_rounds and feature == "submit":
                        result["requests"] = needs
                elif phase.startswith("answer crew requests "):
                    self.assertEqual(feature, "draft")
                    number = int(phase.rsplit(" ", 1)[-1])
                    waiting = needs[number - 1:] if progressive else needs
                    self.assertEqual(payload["inbox"], [
                        {"from_feature": "submit", "finding_id": f"followup:{number}:submit:{i}", **item}
                        for i, item in enumerate(waiting, 1)])
                    interface = ("update_status(path, app_id, status)" if progressive or number >= peer_rounds
                                 else f"still read only, wording variant {number}")
                    if progressive:
                        interface += "; " + "; ".join(item["concern"] for item in needs[:number])
                    result = {"interface": interface, "plan": f"Storage: {interface}", "requests": [],
                              "answers": [{"finding_id": item["finding_id"], "answer": interface}
                                          for item in payload["inbox"]],
                              "blockers": []}
                elif phase.startswith("recheck crew requests "):
                    self.assertEqual(feature, "submit")
                    number = int(phase.rsplit(" ", 1)[-1])
                    self.assertEqual(payload["your_requests"], needs[number - 1:] if progressive else needs)
                    interface = payload["peer_designs"]["draft"]["interface"]
                    waiting = (needs[number:] if progressive
                               else [] if "update_status(" in interface else needs)
                    if progressive:
                        self.assertIn(needs[number - 1]["concern"], interface)
                    result = {"requests": waiting}
                elif phase == "adopt shared contract":
                    self.assertEqual(payload["shared_contract"], [decision])
                    result = {"interface": "revised interface", "plan": decision, "requests": [],
                              "answers": [{"finding_id": m["finding_id"], "answer": "Aligned"}
                                          for m in payload["inbox"]],
                              "blockers": ["Still no compatible interface"]
                              if unresolved and feature == "submit" else []}
                elif phase == "integration repair":
                    self.assertEqual(feature, "submit")
                    self.assertEqual(payload["failures"][0]["name"], "restart")
                    result = {"files": [{"path": "draft.py" if foreign_repair else "submit.py",
                                         "content": "print('repaired')"}]}
                else:
                    self.assertEqual(phase, "build preview")
                    if long_design:
                        self.assertEqual(payload["designs"]["submit"]["plan"], long_plan)
                        self.assertEqual(payload["designs"]["submit"]["interface"], long_interface)
                    if progressive or 0 < peer_rounds <= 2:
                        self.assertIn("update_status(", payload["designs"]["draft"]["interface"])
                    else:
                        self.assertEqual(payload["designs"]["draft"]["interface"], "revised interface")
                    if conflict:
                        self.assertEqual(payload["shared_contract"], [decision])
                        self.assertTrue(all(x["plan"] == decision for x in payload["designs"].values()))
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
        with self.assertRaisesRegex(ValueError, r"artifact\.plan has 8001 characters"):
            self.simulate(invalid_design=2)


    def test_conflicting_state_contracts_are_reconciled_before_any_build(self):
        result, events = self.simulate(conflict=True)
        resolution = events.index("Reconcile shared contract")
        self.assertEqual(events.count("Reconcile shared contract"), 1)
        for f in ("draft", "status", "submit"):
            self.assertLess(events.index(f"{f}: reply and revise"), resolution)
            self.assertLess(resolution, events.index(f"{f}: adopt shared contract"))
            self.assertLess(events.index(f"{f}: adopt shared contract"), events.index(f"{f}: build preview"))
        self.assertIn("update_status", result["collaboration"]["shared_contract"][0])

    def test_reconciliation_remains_bounded_and_stops_unresolved_design(self):
        with self.assertRaisesRegex(ValueError, "still has blockers after contract reconciliation"):
            self.simulate(conflict=True, unresolved=True)

    def test_long_design_survives_review_and_builder_handoff(self):
        result, events = self.simulate(long_design=True)
        design = result["collaboration"]["revised_designs"]["submit"]
        self.assertGreater(len(design["plan"]), 2600)
        self.assertGreater(len(design["interface"]), 2000)
        self.assertEqual(events.count("submit: design"), 1)

    def test_missing_peer_operation_gets_two_targeted_rounds_without_pm(self):
        result, events = self.simulate(peer_rounds=2)
        self.assertNotIn("Reconcile shared contract", events)
        for i in (1, 2):
            owner = events.index(f"draft: answer crew requests {i}")
            requester = events.index(f"submit: recheck crew requests {i}")
            self.assertLess(owner, requester)
            self.assertLess(requester, events.index("draft: build preview"))
        self.assertFalse(any(e.startswith(("status: answer", "status: recheck")) for e in events))
        self.assertEqual(len(result["collaboration"]["crew_followups"]), 2)

    def test_rewording_without_closing_requests_escalates_to_pm_before_build(self):
        _, events = self.simulate(peer_rounds=3)
        self.assertLess(events.index("submit: recheck crew requests 2"),
                        events.index("Reconcile shared contract"))
        self.assertLess(events.index("Reconcile shared contract"), events.index("draft: build preview"))
        self.assertNotIn("draft: answer crew requests 3", events)

    def test_followups_continue_past_two_rounds_when_open_issues_fall(self):
        result, events = self.simulate(peer_rounds=4, progressive=True)
        self.assertNotIn("Reconcile shared contract", events)
        self.assertLess(events.index("submit: recheck crew requests 4"),
                        events.index("draft: build preview"))
        self.assertEqual([step["open_issues"] for step in result["collaboration"]["crew_followups"]],
                         [3, 2, 1, 0])

    def test_reciprocal_requests_preserve_both_owner_revisions(self):
        ids = ("draft", "submit")
        revisions = {"draft": "update_status(path, app_id, status)", "submit": "SUBMITTED status enum"}
        builder_inputs = {}

        def decide(_, task, *, stage, response_format, **kwargs):
            payload = json.loads(task.rsplit("\n", 1)[-1])
            if stage == "Product backlog":
                return json.dumps({"epics": [{"title": "Fictional loans", "features": [
                    {"id": f, "title": f, "depends_on": [], "acceptance": [f"{f} works"]} for f in ids
                ]}]})
            if stage == "Feature crew staffing":
                return json.dumps({"crews": [
                    {"feature": f, "lead": "architect", "critic": "qa", "builder": "implementer"} for f in ids
                ]})
            feature, phase = stage.split(": ", 1)
            peer = next(f for f in ids if f != feature)
            if phase == "design":
                result = {"interface": "initial", "plan": "initial plan"}
            elif phase == "cross-crew challenge":
                result = {"findings": []}
            elif phase == "reply and revise":
                result = {"interface": "initial", "plan": "initial plan", "answers": [], "blockers": [],
                          "requests": [{"target": peer, "concern": revisions[peer]}]}
            elif phase == "answer crew requests 1":
                self.assertEqual(len(payload["inbox"]), 1)
                item = payload["inbox"][0]
                self.assertEqual((item["from_feature"], item["concern"]), (peer, revisions[feature]))
                result = {"interface": revisions[feature], "plan": "Publish " + revisions[feature],
                          "answers": [{"finding_id": item["finding_id"], "answer": "Added"}],
                          "blockers": [], "requests": []}
            elif phase == "recheck crew requests 1":
                self.assertNotIn("inbox", payload)
                self.assertEqual(set(response_format["json_schema"]["schema"]["properties"]), {"requests"})
                self.assertEqual(payload["peer_designs"][peer]["interface"], revisions[peer])
                result = {"requests": []}
            else:
                self.assertEqual(phase, "build preview")
                builder_inputs[feature] = payload["designs"]
                result = {"files": [{"path": f"{feature}.py", "content": "pass"}]}
            return json.dumps(result)

        run("Build a fictional loan workflow", decide=decide, approve=lambda _: True, emit=lambda _: None)
        for feature in ids:
            for owner in ids:
                design = builder_inputs[feature][owner]
                self.assertEqual(design["interface"], revisions[owner])
                self.assertEqual(design["plan"], "Publish " + revisions[owner])
                self.assertEqual(len(design["answers"]), 1)
