from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier, Event
from unittest.mock import Mock, patch
import unittest
from uuid import uuid4

from examples.loan_crew_pilot import BRIEF, CHECKS
from loan_crew_fixture import PEER_ANSWER, PEER_RECHECK, LoanModel
from team_agents.agent_retry import CreditsUnavailable, EmptyModelResponse, LocalInferenceTimeout, RunStopped, TransientTimeout
from team_agents.candidate_store import candidate_digest
from team_agents.qa_verify import runtime_problem
from team_agents.run_checkpoint import RunCheckpoint
from workflows import feature_crews
from workflows.feature_crews import run
from workflows.integration_qa import IntegrationSuite


def lifecycles(items):
    board = {}
    for item in items:
        board.setdefault(item["id"], []).append(item)
    return board


class FeatureCrewTests(unittest.TestCase):
    def simulate(self, *, overlap=False, cycle=False, ignore=False, reject=False,
                 integration=None, foreign_repair=False, invalid_target=0, invalid_design=0,
                 long_design=False, conflict=False, unresolved=False, peer_rounds=0, progressive=False,
                 invalid_answers=0, explicit=False, bad_contract_replies=0, board=lambda item: None,
                 checkpoint=None, reconciliation_note="", amendable=False, second_gap=False):
        design_barrier = Barrier(2)
        build_barrier = Barrier(2)
        events = []
        decision = "draft owns loan_store.py and publishes update_status(path, app_id, status)"
        need = {"target": "draft", "concern": "Publish a status writer in the storage API"}
        needs = [need] + ([{"target": "draft", "concern": f"Specify {detail}"}
                            for detail in ("path ownership", "return type", "error behavior")]
                           if progressive else [])
        long_plan = "Design and integration details. " * 300
        long_interface = "Public types, calls, and errors. " * 150
        features = [
            {"id": f, "title": f, "acceptance": [f"{f} works"], "depends_on": deps}
            for f, deps in (("draft", ["submit"] if cycle else []), ("status", []),
                            ("submit", ["draft", "status"]))
        ]

        brief = "Create a fictional loan application"
        requirement = "Store all mutable records in one SQLite database."
        if explicit:
            brief += """
## Backlog and crew boundaries
1. draft: Save drafts.
2. status: Read status.
3. submit: Submit the draft.
   Depends on: draft, status
## Shared requirements
""" + requirement

        final_decisions = ([f"Operator decision (within the original brief): {reconciliation_note}", decision]
                           if reconciliation_note else [decision])

        def decide(_, task, *, stage, **kwargs):
            payload = json.loads(task.rsplit("\n", 1)[-1])
            events.append(stage)
            if explicit and ": " in stage:
                self.assertEqual(payload["original_brief"], brief)
                self.assertIn(requirement, payload["original_brief"])
            if stage == "Product backlog":
                result = {"epics": [{"title": "Fictional loans", "features": features}]}
            elif stage == "Feature crew staffing":
                result = {"crews": [{"feature": f["id"], "lead": "architect", "critic": "qa",
                                     "builder": "implementer"} for f in features]}
            elif stage == "Reconcile shared contract":
                if reconciliation_note:
                    self.assertEqual(payload["operator_reconciliation_decision"], reconciliation_note)
                    self.assertIn("without changing the original scope", task)
                if peer_rounds:
                    self.assertEqual(payload["crew_replies"]["submit"]["requests"], [need])
                else:
                    self.assertIn("no status writer", payload["crew_replies"]["submit"]["blockers"][0])
                if explicit:
                    self.assertEqual(payload["goal"], brief)
                    self.assertIn("Crew replies and their citations are proposals, not requirements", task)
                    if events.count(stage) == 2:
                        self.assertIn("Remove dependencies", payload["prior_validation_error"])
                    if events.count(stage) <= bad_contract_replies:
                        return json.dumps({"decisions": ["Use an external API"],
                                           "blockers": ["Outside API requires credentials"]})
                result = {"decisions": [decision], "blockers": []}
            elif stage == "Amend shared contract":
                self.assertEqual(payload["shared_contract"], final_decisions)
                self.assertEqual(payload["adoption_blockers"], {"submit": ["Still no compatible interface"]})
                self.assertIn("Never broaden access", task)
                result = {"decisions": ["Intake owns a linked-party read permission."], "blockers": []}
            elif stage == "Amend shared contract 2":
                self.assertEqual(payload["adoption_blockers"], {"status": ["Missing school read seam"]})
                self.assertIn("Intake owns a linked-party read permission.", payload["shared_contract"])
                result = {"decisions": ["Intake provides the selected school ID to authorized funding callers."],
                          "blockers": []}
            else:
                feature, phase = stage.split(": ", 1)
                if phase == "design":
                    if feature != "submit":
                        design_barrier.wait(timeout=3)
                    if feature == "submit" and invalid_design:
                        attempts = events.count(stage)
                        self.assertIn("plan: 24000", _)
                        if attempts == 2:
                            self.assertEqual(payload["prior_validation_error"],
                                             "artifact.plan has 24001 characters; limit is 24000.")
                        if attempts <= invalid_design:
                            return json.dumps({"interface": "initial interface", "plan": "x" * 24001})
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
                              "answers": {item["finding_id"]: interface for item in payload["inbox"]},
                              "blockers": []}
                    self.assertTrue(all("answers" not in design and "requests" not in design
                                        for design in payload["peer_designs"].values()))
                    self.assertNotIn("answers", payload["design"])
                    self.assertNotIn('"submit:1"', task)
                    answer_schema = kwargs["response_format"]["json_schema"]["schema"]["properties"]["answers"]
                    current_ids = [item["finding_id"] for item in payload["inbox"]]
                    self.assertEqual(answer_schema["required"], current_ids)
                    self.assertFalse(answer_schema["additionalProperties"])
                    if number == 1 and invalid_answers:
                        attempt = events.count(stage)
                        if attempt == 2:
                            self.assertIn(current_ids[-1], payload["prior_validation_error"])
                        if attempt <= invalid_answers:
                            result["answers"]["submit:1"] = result["answers"].pop(current_ids[-1])
                elif phase.startswith("recheck crew requests "):
                    self.assertEqual(feature, "submit")
                    number = int(phase.rsplit(" ", 1)[-1])
                    asked = payload["your_requests"]
                    self.assertEqual([{k: v for k, v in r.items() if k != "request_id"} for r in asked],
                                     needs[number - 1:] if progressive else needs)
                    interface = payload["peer_designs"]["draft"]["interface"]
                    waiting = (needs[number:] if progressive
                               else [] if "update_status(" in interface else needs)
                    if progressive:
                        self.assertIn(needs[number - 1]["concern"], interface)
                    met = asked[:1] if progressive else [] if waiting else asked
                    result = {"verified": [r["request_id"] for r in met], "requests": waiting}
                elif phase == "adopt shared contract" or phase.startswith("adopt amended contract"):
                    expected = final_decisions + (["Intake owns a linked-party read permission."]
                                                 if phase.startswith("adopt amended") else [])
                    if phase == "adopt amended contract 2":
                        expected = expected + ["Intake provides the selected school ID to authorized funding callers."]
                    self.assertEqual(payload["shared_contract"], expected)
                    result = {"interface": "revised interface", "plan": decision,
                              "blockers": ["Still no compatible interface"]
                              if unresolved and feature == "submit"
                              and (not amendable or phase == "adopt shared contract") else []}
                    if second_gap and phase == "adopt amended contract" and feature == "status":
                        result["blockers"] = ["Missing school read seam"]
                    if explicit or reconciliation_note:
                        self.assertNotIn("inbox", payload)
                        self.assertNotIn("peer_designs", payload)
                        self.assertEqual(set(payload["previous_own_design"]), {"interface", "plan"})
                        self.assertIn("required interface missing from the contract", task)
                        self.assertNotIn("answers",
                            kwargs["response_format"]["json_schema"]["schema"]["properties"])
                    else:
                        result.update(requests=[], answers=[
                            {"finding_id": m["finding_id"], "answer": "Aligned"} for m in payload["inbox"]])
                elif phase == "integration repair":
                    self.assertEqual(feature, "submit")
                    self.assertEqual(payload["failures"][0]["name"], "restart")
                    result = {"files": [{"path": "draft.py" if foreign_repair else "submit.py",
                                         "content": "print('repaired')"}], "requests": []}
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
                        self.assertEqual(payload["shared_contract"], final_decisions + (
                            ["Intake owns a linked-party read permission."] if amendable else []) + (
                            ["Intake provides the selected school ID to authorized funding callers."]
                            if second_gap else []))
                        self.assertTrue(all(x["plan"] == decision for x in payload["designs"].values()))
                    if feature == "submit":
                        self.assertEqual(set(payload["dependency_files"]), {"draft", "status"})
                    else:
                        build_barrier.wait(timeout=3)
                    result = {"files": [{"path": "draft.py" if overlap else f"{feature}.py",
                                         "content": "pass"}]}
            return json.dumps(result)

        answers = iter([True, not reject])
        return run(brief, decide=decide,
                   approve=lambda _: next(answers), emit=lambda _: None,
                   integration=integration, board=board, checkpoint=checkpoint,
                   reconciliation_note=reconciliation_note), events

    def test_parallel_collaboration_then_dependency_order(self):
        result, events = self.simulate()
        self.assertEqual(result["collaboration"]["waves"], [["draft", "status"], ["submit"]])
        self.assertEqual(result["verification"], "NOT_RUN")
        self.assertEqual(len(result["implementation_preview"]["files"]), 3)
        self.assertLess(events.index("status: build preview"), events.index("submit: build preview"))

    def test_explicit_brief_reaches_design_and_build_without_escalation(self):
        result, stages = self.simulate(explicit=True)
        self.assertNotIn("Product backlog", stages)
        self.assertNotIn("Reconcile shared contract", stages)
        self.assertIn("draft: design", stages)
        self.assertIn("submit: build preview", stages)
        self.assertEqual(result["collaboration"]["waves"], [["draft", "status"], ["submit"]])
        self.assertEqual(result["verification"], "NOT_RUN")

    def test_explicit_backlog_keeps_requirements_and_dependencies(self):
        brief = """# Demo
## Backlog and crew boundaries
Use exactly these features.
1. draft: Save a draft.
2. `submit` — Submit the draft only once.
   Depends on: draft
## Acceptance checks
1. This is not a feature.
"""
        backlog = feature_crews._explicit_backlog(brief)
        features = backlog["epics"][0]["features"]
        self.assertEqual([(f["id"], f["acceptance"], f["depends_on"]) for f in features],
                         [("draft", ["Save a draft."], []),
                          ("submit", ["Submit the draft only once."], ["draft"])])
        self.assertEqual([[f["id"] for f in wave] for wave in feature_crews._batches(features)],
                         [["draft"], ["submit"]])
        self.assertIsNone(feature_crews._explicit_backlog("Build a loan application."))

    def test_explicit_backlog_validation_precedes_model_and_approval(self):
        for features, error in (
            ("", "0 features"),
            ("1. draft: Save.\n2. draft: Open.", "Duplicate feature IDs"),
            ("1. draft: Save.\n   Depends on: missing", "unknown dependency"),
            ("1. draft: Save.\n   Depends on: draft", "cycle"),
            ("1. draft:", "nonempty string"),
            ("1. draft: Save.\n2. Missing a feature ID", "numbered line"),
            ("1. Draft: Save.", "Invalid feature ID"),
        ):
            with self.subTest(features=features):
                model, approve, progress = Mock(), Mock(), Mock()
                with self.assertRaisesRegex(feature_crews.InvalidArtifact, error):
                    run("## Backlog and crew boundaries\n" + features, decide=model,
                        approve=approve, emit=lambda _: None, progress=progress)
                model.assert_not_called()
                approve.assert_not_called()
                self.assertEqual(progress.call_args.args[:2], ("Product backlog", "failed"))

    def test_explicit_staffing_corrects_display_titles_before_checkpoint(self):
        brief = """## Backlog and crew boundaries
1. credit_decision: Record a scripted decision.
2. school_funding: Reject funding while the hold is active.
"""
        ids = ["credit_decision", "school_funding"]
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = RunCheckpoint(Path(tmp) / "run.sqlite3", str(uuid4()))
            attempts = []
            progress = []

            def decide(_, task, *, stage, response_format, **kwargs):
                if stage != "Feature crew staffing":
                    raise ValueError("stop after validated staffing")
                self.assertEqual(checkpoint.saved(), 0)
                payload = json.loads(task.rsplit(chr(10), 1)[-1])
                schema = response_format["json_schema"]["schema"]
                self.assertEqual(schema["properties"]["crews"]["items"]["properties"]["feature"]["enum"], ids)
                self.assertEqual(payload["required_feature_ids"], ids)
                attempts.append(payload)
                names = ids if len(attempts) == 2 else ["Credit decision", "School funding"]
                if len(attempts) == 2:
                    self.assertIn("Credit decision", payload["prior_validation_error"])
                return json.dumps({"crews": [
                    {"feature": f, "lead": "architect", "critic": "qa", "builder": "implementer"}
                    for f in names]})

            with self.assertRaisesRegex(ValueError, "stop after validated staffing"):
                run(brief, decide=decide, approve=lambda _: True, emit=lambda _: None,
                    checkpoint=checkpoint, progress=lambda *a: progress.append(a))
            self.assertEqual(len(attempts), 2)
            self.assertEqual(checkpoint.saved(), 1)
            staffing = [entry for entry in progress if entry[0] == "Feature crew staffing"]
            self.assertEqual([entry[1] for entry in staffing], ["running", "done"])

    def test_staffing_checks_coverage_roster_and_critic_independence(self):
        roster = {role: None for role in ("architect", "qa", "implementer")}
        valid = {"feature": "draft", "lead": "architect", "critic": "qa", "builder": "implementer"}
        for crews, problem in (
            ([valid, valid], "Duplicate or unexpected IDs: draft"),
            ([{**valid, "builder": "not_a_role"}], "unknown roster IDs: not_a_role"),
            ([{**valid, "critic": "implementer"}], "critic distinct"),
        ):
            with self.subTest(problem=problem), self.assertRaisesRegex(feature_crews.InvalidArtifact, problem):
                feature_crews._check_staffing({"crews": crews}, ["draft"], roster)

    def test_empty_backlog_and_long_id_are_corrected_before_checkpoint(self):
        for invalid in ({"epics": []}, {"epics": [{"title": "Loan demo", "features": [
                {"id": "s" * 81, "title": "School",
                 "acceptance": ["works"], "depends_on": []}]}]}):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as tmp:
                checkpoint = RunCheckpoint(Path(tmp) / "run.sqlite3", str(uuid4()))
                attempts, stages_seen = [], []

                def decide(_, task, *, stage, **kwargs):
                    self.assertEqual(stage, "Product backlog")
                    self.assertEqual(checkpoint.saved(), 0)
                    payload = json.loads(task.rsplit("\n", 1)[-1])
                    attempts.append(payload)
                    if len(attempts) == 1:
                        return json.dumps(invalid)
                    self.assertIn("0 features" if not invalid["epics"] else "1 to 80",
                                  payload["prior_validation_error"])
                    return json.dumps({"epics": [{"title": "Loan demo", "features": [
                        {"id": "school_funding", "title": "School", "acceptance": ["works"], "depends_on": []}
                    ]}]})

                self.assertIsNone(run("Demo", decide=decide, approve=lambda _: False, emit=lambda _: None,
                                      checkpoint=checkpoint, progress=lambda *args: stages_seen.append(args)))
                self.assertEqual(len(attempts), 2)
                self.assertEqual(checkpoint.saved(), 1)
                self.assertEqual([status for _, status, _ in stages_seen], ["running", "done"])

    def test_resume_redoes_legacy_empty_backlog_under_same_run_id(self):
        original_digest = feature_crews._digest

        def legacy_digest(value):
            if isinstance(value, tuple) and value[0] == "backlog-v1":
                return original_digest(value[1])
            return original_digest(value)

        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = RunCheckpoint(Path(tmp) / "run.sqlite3", str(uuid4()))
            with (patch.object(feature_crews, "_digest", side_effect=legacy_digest),
                  patch.object(feature_crews, "_check_backlog")):
                run("Demo", decide=lambda *_a, **_kw: '{"epics":[]}', approve=lambda _: False,
                    emit=lambda _: None, checkpoint=checkpoint)
            self.assertEqual(checkpoint.saved(), 1)
            model, events = LoanModel(), []
            run("Demo", decide=model, approve=lambda _: False, emit=events.append, checkpoint=checkpoint)
            self.assertEqual(model.calls, ["Product backlog"])
            self.assertIn("[checkpoint] Redoing a saved reply that failed validation: Product backlog", events)

    def test_credit_grace_retries_only_the_failed_step_and_stays_cancellable(self):
        target = "draft: cross-crew challenge"
        for mode in ("recovered", "exhausted", "stopped"):
            with self.subTest(mode=mode):
                model, attempts, waits = LoanModel(), [], []
                stopped = Event()

                def check_stop():
                    if stopped.is_set():
                        raise RunStopped("Stopped.")

                def wait_for_credits(delay, check):
                    waits.append(delay)
                    if mode == "stopped":
                        stopped.set()
                    check()

                def decide(system, task, *, stage, **kwargs):
                    if stage == target:
                        attempts.append((system, task, kwargs))
                        if mode != "recovered" or len(attempts) <= 2:
                            raise CreditsUnavailable("router returned HTTP 402")
                    return model(system, task, stage=stage, **kwargs)

                with patch.object(feature_crews, "_wait_for_credits", side_effect=wait_for_credits):
                    def action():
                        return run(BRIEF, decide=decide, approve=lambda _: True, emit=lambda _: None,
                                   check_stop=check_stop)

                    if mode == "recovered":
                        self.assertTrue(action()["implementation_preview"]["files"])
                        self.assertEqual(waits, [30, 60])
                        self.assertEqual(len(attempts), 3)
                        self.assertEqual(model.calls.count("draft: design"), 1)
                    elif mode == "exhausted":
                        with self.assertRaisesRegex(CreditsUnavailable, "top-up grace period"):
                            action()
                        self.assertEqual(waits, [30, 60, 120, 240])
                        self.assertEqual(len(attempts), 5)
                    else:
                        with self.assertRaises(RunStopped):
                            action()
                        self.assertEqual(waits, [30])
                        self.assertEqual(len(attempts), 1)
                    self.assertTrue(all(attempt == attempts[0] for attempt in attempts))

    def test_empty_router_reply_gets_one_changed_attempt_within_the_same_stage(self):
        target = "draft: reply and revise"
        for recover in (True, False):
            with self.subTest(recover=recover):
                model, attempts = LoanModel(), []

                def decide(system, task, *, stage, **kwargs):
                    if stage == target:
                        attempts.append(task)
                        if len(attempts) == 1 or not recover:
                            raise EmptyModelResponse("router returned no text content; request ID: private")
                    return model(system, task, stage=stage, **kwargs)

                def action():
                    return run(BRIEF, decide=decide, approve=lambda _: True, emit=lambda _: None)

                if recover:
                    self.assertTrue(action()["implementation_preview"]["files"])
                else:
                    with self.assertRaises(EmptyModelResponse):
                        action()
                self.assertEqual(len(attempts), 2)
                self.assertNotIn("previous response contained no text", attempts[0])
                self.assertIn("previous response contained no text", attempts[1])
                self.assertNotIn("request ID: private", attempts[1])

    def test_gateway_timeout_in_build_has_one_retry_at_the_normal_timeout(self):
        target = "draft: build preview"
        for recovered in (True, False):
            with self.subTest(recovered=recovered), tempfile.TemporaryDirectory() as tmp:
                checkpoint = RunCheckpoint(Path(tmp) / "run.sqlite3", str(uuid4()))
                model, attempts = LoanModel(), []

                def decide(system, task, *, stage, **kwargs):
                    if stage == target:
                        attempts.append(kwargs["timeout"])
                        if len(attempts) == 1 or not recovered:
                            raise TransientTimeout("router returned HTTP 524")
                    return model(system, task, stage=stage, **kwargs)

                action = lambda: run(BRIEF, decide=decide, approve=lambda _: True,
                                     emit=lambda _: None, checkpoint=checkpoint)
                if recovered:
                    self.assertTrue(action()["implementation_preview"]["files"])
                else:
                    with self.assertRaisesRegex(TransientTimeout, "HTTP 524"):
                        action()
                self.assertEqual(attempts, [feature_crews.MODEL_TIMEOUT_SECONDS] * 2)

    def test_local_timeout_retries_only_the_failed_revision_within_the_checkpoint_budget(self):
        target = "draft: reply and revise"
        for outcome in ("recovered", "timed out", "stopped"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.sqlite3"
                run_id = str(uuid4())
                checkpoint = RunCheckpoint(path, run_id)
                model, attempts, log = LoanModel(), [], []
                stopped = Event()

                def decide(system, task, *, stage, **kwargs):
                    if stage == target:
                        attempts.append((task, kwargs.get("timeout")))
                        if len(attempts) == 1 or outcome == "timed out":
                            if outcome == "stopped":
                                stopped.set()
                            raise LocalInferenceTimeout("Local model request timed out.")
                    return model(system, task, stage=stage, **kwargs)

                def check_stop():
                    if stopped.is_set():
                        raise RunStopped("Stopped by request.")

                def execute():
                    return run(BRIEF, decide=decide, approve=lambda _: True, emit=log.append,
                               checkpoint=checkpoint, check_stop=check_stop)

                if outcome == "recovered":
                    self.assertIsNotNone(execute())
                    self.assertEqual(model.calls.count(target), 1)
                    self.assertTrue(any("Retrying this agent once" in line for line in log))
                else:
                    with self.assertRaises(RunStopped if outcome == "stopped" else LocalInferenceTimeout):
                        execute()
                    self.assertNotIn(target, model.calls)
                self.assertEqual([seconds for _, seconds in attempts],
                                 [240] if outcome == "stopped" else [240, 360])
                self.assertTrue(all(task == attempts[0][0] for task, _ in attempts))
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM crew_calls WHERE stage = ?",
                                                (target,)).fetchone()[0], len(attempts))

    def test_timeout_and_artifact_correction_each_get_one_attempt(self):
        target = "draft: reply and revise"
        for failures in (("timeout", "invalid"), ("invalid", "timeout")):
            with self.subTest(failures=failures), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.sqlite3"
                checkpoint = RunCheckpoint(path, str(uuid4()))
                model, attempts = LoanModel(), []

                def decide(system, task, *, stage, **kwargs):
                    if stage != target:
                        return model(system, task, stage=stage, **kwargs)
                    failure = (*failures, None)[len(attempts)]
                    payload = json.loads(task.rsplit("\n", 1)[-1])
                    attempts.append((kwargs.get("timeout"), payload.get("prior_validation_error")))
                    if failure == "timeout":
                        raise LocalInferenceTimeout("Local model request timed out.")
                    reply = model(system, task, stage=stage, **kwargs)
                    if failure == "invalid":
                        return json.dumps({**json.loads(reply), "interface": "x" * 12001})
                    return reply

                result = run(BRIEF, decide=decide, approve=lambda _: True,
                             emit=lambda _: None, checkpoint=checkpoint)
                self.assertIsNotNone(result)
                error = "artifact.interface has 12001 characters; limit is 12000."
                self.assertEqual(attempts, [(240, None), (360, None), (360, error)]
                                 if failures[0] == "timeout" else
                                 [(240, None), (240, error), (360, error)])
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*), COUNT(result) FROM crew_calls WHERE stage = ?",
                                                (target,)).fetchone(), (3, 1))

    def test_doubled_limits_accept_larger_feature_artifacts(self):
        schema = feature_crews.obj(interface=feature_crews.STR, plan=feature_crews.STR,
                                   note=feature_crews.STR)
        feature_crews._check({"interface": "x" * 12000, "plan": "y" * 24000,
                              "note": "z" * 4000}, schema)
        with self.assertRaisesRegex(ValueError, "limit is 4000"):
            feature_crews._check({"interface": "x", "plan": "y", "note": "z" * 4001}, schema)
        feature_crews._check_backlog({"epics": [{"features": [
            {"id": "a" * 80, "acceptance": ["works"], "depends_on": []}
        ]}]}, [])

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
        result, events = self.simulate(integration=suite, foreign_repair=True)
        self.assertEqual(result["verification"], "CHANGES_REQUIRED")
        self.assertIn("return exactly your saved owned paths: submit.py",
                      result["integration_evidence"][-1]["repair_blocker"])
        self.assertEqual(events.count("submit: integration repair"), 2)
        suite.run.assert_called_once()
        self.assertEqual(result["implementation_preview"]["files"], suite.run.call_args.args[0])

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
        with self.assertRaisesRegex(ValueError, r"artifact\.plan has 24001 characters"):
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

    def test_explicit_contract_recovers_from_an_out_of_scope_blocker(self):
        result, stages = self.simulate(explicit=True, conflict=True, bad_contract_replies=1)
        self.assertEqual(stages.count("Reconcile shared contract"), 2)
        self.assertIn("update_status", result["collaboration"]["shared_contract"][0])
        self.assertIn("submit: build preview", stages)

    def test_resume_with_decision_reuses_upstream_replies_and_keeps_contract(self):
        note = "Intake owns the retry contract; each feature stores its own receipts."
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = RunCheckpoint(Path(tmp) / "run.sqlite3", str(uuid4()))
            with self.assertRaises(feature_crews.InvalidArtifact):
                self.simulate(explicit=True, conflict=True, bad_contract_replies=2, checkpoint=checkpoint)
            result, stages = self.simulate(explicit=True, conflict=True, checkpoint=checkpoint,
                                           reconciliation_note=note)
        self.assertEqual(stages[0], "Reconcile shared contract")
        self.assertEqual(stages.count("Reconcile shared contract"), 1)
        self.assertIn(note, result["collaboration"]["shared_contract"][0])
        self.assertIn("submit: build preview", stages)
        self.assertEqual(result["verification"], "NOT_RUN")

    def test_explicit_adoption_amends_one_missing_interface_before_build(self):
        result, events = self.simulate(explicit=True, conflict=True, unresolved=True, amendable=True)
        self.assertEqual(events.count("Amend shared contract"), 1)
        for feature in ("draft", "status", "submit"):
            self.assertLess(events.index("Amend shared contract"), events.index(f"{feature}: adopt amended contract"))
            self.assertLess(events.index(f"{feature}: adopt amended contract"),
                            events.index(f"{feature}: build preview"))
        self.assertIn("linked-party read permission", result["collaboration"]["shared_contract"][-1])
        self.assertEqual(result["verification"], "NOT_RUN")

    def test_amendments_continue_when_new_gaps_replace_a_resolved_blocker(self):
        result, events = self.simulate(explicit=True, conflict=True, unresolved=True,
                                       amendable=True, second_gap=True)
        self.assertIn("Amend shared contract 2", events)
        self.assertNotIn("Amend shared contract 3", events)
        self.assertLess(events.index("status: adopt amended contract 2"),
                        events.index("status: build preview"))
        self.assertIn("selected school ID", result["collaboration"]["shared_contract"][-1])

    def test_explicit_adoption_still_stops_on_a_real_blocker(self):
        with self.assertRaisesRegex(feature_crews.InvalidArtifact, "still has blockers"):
            self.simulate(explicit=True, conflict=True, unresolved=True)

    def test_explicit_contract_still_stops_after_one_failed_correction(self):
        with self.assertRaisesRegex(feature_crews.InvalidArtifact, "Could not choose a shared contract"):
            self.simulate(explicit=True, conflict=True, bad_contract_replies=2)

    def test_reconciliation_remains_bounded_and_stops_unresolved_design(self):
        with self.assertRaisesRegex(ValueError, "still has blockers after contract reconciliation"):
            self.simulate(conflict=True, unresolved=True)

    def test_long_design_survives_review_and_builder_handoff(self):
        result, events = self.simulate(long_design=True)
        design = result["collaboration"]["revised_designs"]["submit"]
        self.assertGreater(len(design["plan"]), 8000)
        self.assertGreater(len(design["interface"]), 4622)
        self.assertEqual(events.count("submit: design"), 1)

    def test_old_round_id_is_corrected_before_requester_recheck(self):
        result, events = self.simulate(peer_rounds=4, progressive=True, invalid_answers=1)
        owner = "draft: answer crew requests 1"
        requester = "submit: recheck crew requests 1"
        self.assertEqual(events.count(owner), 2)
        self.assertEqual(events.count(requester), 1)
        self.assertGreater(events.index(requester), events.index(owner) + 1)
        replies = result["collaboration"]["crew_followups"][0]["owner_replies"]["draft"]["answers"]
        self.assertEqual(len({reply["finding_id"] for reply in replies}), 4)

    def test_persistently_invalid_peer_answer_does_not_advance(self):
        with self.assertRaisesRegex(ValueError, "artifact.answers must have exactly these fields"):
            self.simulate(peer_rounds=4, progressive=True, invalid_answers=2)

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
                          "answers": {item["finding_id"]: "Added"},
                          "blockers": [], "requests": []}
            elif phase == "recheck crew requests 1":
                self.assertNotIn("inbox", payload)
                self.assertEqual(set(response_format["json_schema"]["schema"]["properties"]),
                                 {"verified", "requests"})
                self.assertEqual(payload["peer_designs"][peer]["interface"], revisions[peer])
                result = {"verified": [payload["your_requests"][0]["request_id"]], "requests": []}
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

    def test_workboard_shows_requester_owner_revision_and_verification(self):
        posted = []
        self.simulate(peer_rounds=2, board=posted.append)
        board = lifecycles(posted)
        first, second = board["followup:1:submit:1"], board["followup:2:submit:1"]
        self.assertEqual({(i["requester"], i["owner"], i["kind"]) for i in first + second},
                         {("submit", "draft", "request")})
        # Round 1: the owner rewrote its design, but the requester's need was not met.
        self.assertEqual([i["status"] for i in first], ["open", "revised", "reopened"])
        self.assertEqual([i["status"] for i in second], ["open", "revised", "verified"])
        self.assertEqual([i["revision"] for i in second], ["design r3", "design r4", "design r4"])

    def two_crews(self, answer, recheck, *, requests=1):
        """draft owns storage; submit asks it for something in follow-up rounds."""
        ids, events = ("draft", "submit"), []

        def decide(_, task, *, stage, **kwargs):
            payload = json.loads(task.rsplit("\n", 1)[-1])
            events.append(stage)
            if stage == "Product backlog":
                return json.dumps({"epics": [{"title": "Loans", "features": [
                    {"id": f, "title": f, "depends_on": [], "acceptance": ["works"]} for f in ids]}]})
            if stage == "Feature crew staffing":
                return json.dumps({"crews": [{"feature": f, "lead": "architect", "critic": "qa",
                                              "builder": "implementer"} for f in ids]})
            if stage == "Reconcile shared contract":
                return json.dumps({"decisions": ["draft publishes update_status"], "blockers": []})
            feature, phase = stage.split(": ", 1)
            number = int(phase.rsplit(" ", 1)[-1]) if phase[-1].isdigit() else 0
            if phase == "design":
                result = {"interface": "read only", "plan": "plan"}
            elif phase == "cross-crew challenge":
                result = {"findings": []}
            elif phase in ("reply and revise", "adopt shared contract"):
                result = {"interface": "read only", "plan": "plan", "answers": [], "blockers": [],
                          "requests": [{"target": "draft", "concern": f"need {i}"} for i in range(requests)]
                          if feature == "submit" and phase == "reply and revise" else []}
            elif phase.startswith("answer crew requests"):
                result = {**answer(number), "blockers": [], "requests": [],
                          "answers": {m["finding_id"]: "Done" for m in payload["inbox"]}}
            elif phase.startswith("recheck crew requests"):
                result = recheck(number, payload)
            else:
                result = {"files": [{"path": f"{feature}.py", "content": "pass"}]}
            return json.dumps(result)

        run("Build a fictional loan workflow", decide=decide, approve=lambda _: True, emit=lambda _: None)
        return events

    def test_regrouped_or_reworded_requests_are_not_progress(self):
        # Each round the owner rewords its design and the requester merges its open needs
        # into fewer requests, verifying none. A falling count alone must not keep it going.
        events = self.two_crews(
            lambda n: {"interface": f"wording {n}", "plan": f"plan {n}"},
            lambda n, payload: {"verified": [], "requests": [
                {"target": "draft", "concern": f"merged need {n}"}] * (3 - n)},
            requests=3)
        self.assertIn("draft: answer crew requests 2", events)
        self.assertNotIn("draft: answer crew requests 3", events)
        self.assertLess(events.index("submit: recheck crew requests 2"), events.index("Reconcile shared contract"))

    def test_verified_owner_revision_is_progress(self):
        events = self.two_crews(
            lambda n: {"interface": "update_status(id)", "plan": "publish"},
            lambda n, payload: {"verified": [r["request_id"] for r in payload["your_requests"]], "requests": []})
        self.assertNotIn("Reconcile shared contract", events)

    def test_requester_rechecks_while_unrelated_owner_is_still_answering(self):
        ids = ("storage", "usage", "audit", "report")
        usage_rechecking = Event()

        def decide(_, task, *, stage, **kwargs):
            payload = json.loads(task.rsplit("\n", 1)[-1])
            if stage == "Product backlog":
                return json.dumps({"epics": [{"title": "Notes", "features": [
                    {"id": f, "title": f, "depends_on": [], "acceptance": ["works"]} for f in ids]}]})
            if stage == "Feature crew staffing":
                return json.dumps({"crews": [{"feature": f, "lead": "architect", "critic": "qa",
                                              "builder": "implementer"} for f in ids]})
            feature, phase = stage.split(": ", 1)
            asks = {"usage": "storage", "report": "audit"}
            if phase == "design":
                result = {"interface": "v1", "plan": "plan"}
            elif phase == "cross-crew challenge":
                result = {"findings": []}
            elif phase == "reply and revise":
                result = {"interface": "v1", "plan": "plan", "answers": [], "blockers": [],
                          "requests": [{"target": asks[feature], "concern": "add lookup"}] if feature in asks else []}
            elif phase == "answer crew requests 1":
                if feature == "audit":
                    # The unrelated owner finishes only after usage has started its recheck.
                    self.assertTrue(usage_rechecking.wait(timeout=5), "usage waited for audit")
                result = {"interface": "v2", "plan": "plan", "blockers": [], "requests": [],
                          "answers": {m["finding_id"]: "Added" for m in payload["inbox"]}}
            elif phase == "recheck crew requests 1":
                if feature == "usage":
                    self.assertEqual(payload["peer_designs"]["storage"]["interface"], "v2")
                    usage_rechecking.set()
                result = {"verified": [r["request_id"] for r in payload["your_requests"]], "requests": []}
            else:
                result = {"files": [{"path": f"{feature}.py", "content": "pass"}]}
            return json.dumps(result)

        result = run("Build notes", decide=decide, approve=lambda _: True, emit=lambda _: None)
        self.assertEqual(len(result["collaboration"]["crew_followups"]), 1)

    def test_resume_reuses_old_design_prompts_and_only_runs_unfinished_design(self):
        def interrupt(stage):
            if stage == "submit: design":
                raise SystemExit("Simulated failed design")

        for default_limit, design_limits in feature_crews.LEGACY_TEXT_LIMITS:
            with self.subTest(design_limits=design_limits), tempfile.TemporaryDirectory() as tmp:
                path, run_id = Path(tmp) / "run.sqlite3", str(uuid4())
                first = LoanModel(hold=interrupt)
                approvals = []
                approve = lambda label: approvals.append(label) or True
                with (patch.object(feature_crews, "MAX_TEXT", default_limit),
                      patch.object(feature_crews, "DESIGN_TEXT_LIMITS", design_limits)):
                    with self.assertRaisesRegex(SystemExit, "failed design"):
                        run(BRIEF, decide=first, approve=approve, emit=lambda _: None,
                            checkpoint=RunCheckpoint(path, run_id))
                after = LoanModel()
                events = []
                result = run(BRIEF, decide=after, approve=approve, emit=events.append,
                             checkpoint=RunCheckpoint(path, run_id))
                self.assertIsNotNone(result)
                self.assertEqual([label for label in after.calls if label.endswith(": design")],
                                 ["submit: design"])
                for feature in ("draft", "status", "cli"):
                    self.assertIn(f"[checkpoint] Reused completed reply: {feature}: design", events)
                self.assertEqual(len(approvals), 2)

    def test_rejection_is_never_reused_but_identical_approvals_and_replies_are(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = RunCheckpoint(Path(tmp) / "c.sqlite3", str(uuid4()))
            asked = []
            rejected = run(BRIEF, decide=LoanModel(), approve=lambda label: asked.append(label) and False,
                           emit=lambda _: None, checkpoint=checkpoint)
            self.assertIsNone(rejected)
            approved = run(BRIEF, decide=LoanModel(), approve=lambda label: asked.append(label) or True,
                           emit=lambda _: None, checkpoint=checkpoint)
            # The "no" was not replayed: a person was asked the backlog question again.
            self.assertEqual(asked, [asked[0], asked[0], asked[2]])
            self.assertIn("backlog", asked[0])
            self.assertIn("designs", asked[2])
            replay = LoanModel()
            again = run(BRIEF, decide=replay, approve=lambda label: self.fail(f"asked again: {label}"),
                        emit=lambda _: None, checkpoint=checkpoint)
        self.assertEqual(replay.calls, [])
        self.assertEqual(again["implementation_preview"], approved["implementation_preview"])

    @unittest.skipIf(runtime_problem(), "offline QA sandbox unavailable")
    def test_loan_repair_peer_request_survives_restart_without_repeating_completed_calls(self):
        class Crash(Exception):
            pass

        def crash(stage):
            if stage == PEER_ANSWER:
                raise Crash()

        with tempfile.TemporaryDirectory() as tmp:
            path, run_id = Path(tmp) / "run_checkpoints.sqlite3", str(uuid4())
            first, approvals = LoanModel(hold=crash), []
            with self.assertRaises(Crash):
                run(BRIEF, decide=first, approve=lambda label: approvals.append(label) or True,
                    emit=lambda _: None, integration=IntegrationSuite(CHECKS),
                    checkpoint=RunCheckpoint(path, run_id))
            self.assertEqual(len(approvals), 2)
            self.assertEqual(sorted(s for s in first.calls if s.endswith("integration repair")),
                             [f"{f}: integration repair" for f in ("cli", "draft", "status", "submit")])
            self.assertEqual(first.calls[-1], PEER_ANSWER)

            # A new process: same run ID, same private checkpoint, a fresh model stand-in.
            second, posted = LoanModel(), []
            result = run(BRIEF, decide=second, approve=lambda label: approvals.append(label) or True,
                         emit=lambda _: None, integration=IntegrationSuite(CHECKS),
                         checkpoint=RunCheckpoint(path, run_id), board=posted.append)
            self.assertEqual(second.calls, [PEER_ANSWER, PEER_RECHECK])  # only unfinished inference
            self.assertEqual(len(approvals), 2)  # identical approved artifacts were not re-asked
            with sqlite3.connect(path) as db:  # every outbound call, finished or not, used budget
                self.assertEqual(db.execute("SELECT COUNT(*) FROM crew_calls").fetchone()[0],
                                 len(first.calls) + len(second.calls))

        first_qa, retest = result["integration_evidence"]
        self.assertEqual((first_qa["verdict"], retest["verdict"], result["verification"]),
                         ("CHANGES_REQUIRED", "PASS", "PASS"))
        self.assertEqual(retest["candidate_digest"], candidate_digest(result["implementation_preview"]["files"]))
        exchange = result["repair_requests"]
        self.assertEqual([(r["from_feature"], r["target"]) for r in exchange["requests"]["cli"]], [("cli", "submit")])
        self.assertEqual(exchange["requester_rechecks"]["cli"]["verified"], ["repair:cli:1"])
        board = lifecycles(posted)
        request = board["repair:cli:1"]
        self.assertEqual({(i["requester"], i["owner"]) for i in request}, {("cli", "submit")})
        self.assertEqual([i["status"] for i in request], ["open", "revised", "verified"])
        self.assertNotEqual(request[0]["revision"], request[1]["revision"])  # a new owner file revision
        checks = [items for key, items in board.items() if key.startswith("qa:")]
        self.assertEqual(len(checks), len(CHECKS))
        for items in checks:
            self.assertEqual(items[0]["status"], "failed")
            self.assertEqual(items[-1]["status"], "verified")
            self.assertEqual(items[-1]["revision"], "candidate " + retest["candidate_digest"][:12])
