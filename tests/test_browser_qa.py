import json
import os
from threading import Event
import tempfile
from uuid import uuid4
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
    def test_web_session_binding_catches_unbound_session_before_browser(self):
        suite = LoanBrowserSuite()
        broken = "class Handler:\n    def render(self, db):\n        return session.get('role')\n"
        files = [f for f in FILES if f["path"] != "app.py"] + [{"path": "app.py", "content": broken}]
        self.assertIn("scope at line 2 reads session without a Python binding", suite.delivery_issues("web", files)[0])
        with patch("workflows.browser_qa._docker") as docker:
            result = suite.run(files)
            docker.assert_not_called()
        self.assertEqual(result["checks"][0]["owners"], ["web"])
        self.assertEqual(result["verdict"], "CHANGES_REQUIRED")
        for fixed in (broken.replace("self, db", "self, db, session"),
                      broken.replace("        return", "        session = self.get_session()\n        return"),
                      "def render(session):\n    def inner():\n        return session\n"):
            self.assertEqual(suite.delivery_issues("web", [{"path": "app.py", "content": fixed}]), [])

    def test_shared_connection_must_commit_before_an_explicit_begin(self):
        suite = LoanBrowserSuite()
        bootstrap = "db = sqlite3.connect(path, check_same_thread=False)\nintake.seed_initial_draft(db)\n"
        handler = "def post():\n    db.execute('BEGIN')\nif __name__ == '__main__':\n    serve()\n"
        files = [f for f in FILES if f["path"] != "app.py"]
        with patch("workflows.browser_qa._docker") as docker:
            result = suite.run(files + [{"path": "app.py", "content": bootstrap + handler}])
            docker.assert_not_called()
        self.assertEqual(result["checks"][0]["name"], "web startup transaction")
        self.assertEqual(result["checks"][0]["owners"], ["web"])
        for boot in (bootstrap + "db.commit()\n",
                     bootstrap.replace("check_same_thread=False", "isolation_level=None"),
                     "with sqlite3.connect(path) as db:\n    intake.seed_initial_draft(db)\n"):
            self.assertEqual(suite.delivery_issues("web", [{"path": "app.py", "content": boot + handler}]), [])

    def test_missing_runtime_is_not_a_pass(self):
        suite = select_suite("loan-browser-pilot", None)
        with patch("workflows.browser_qa._docker", return_value=(1, "")):
            result = suite.run(FILES)
        self.assertEqual(result["verdict"], "NOT_RUN")
        self.assertIn("candidate_digest", result)

    def test_missing_servicing_schema_is_routed_to_servicing_before_any_browser_start(self):
        files = [{**f, "content": f["content"].replace("def init_schema(", "def other_schema(")}
                 if f["path"] == "servicing.py" else f for f in FILES]
        with patch("workflows.browser_qa._docker") as docker:
            result = LoanBrowserSuite().run(files)
        docker.assert_not_called()
        self.assertEqual(result["verdict"], "CHANGES_REQUIRED")
        self.assertEqual(result["browser_progress"], -1)
        self.assertEqual(result["checks"][0]["owners"], ["servicing"])
        self.assertIn("servicing.py must define top-level init_schema(db)", result["checks"][0]["reason"])

    def test_shared_sqlite_rejects_python_module_as_database_namespace(self):
        replacements = {
            "app.py": ("FROM loan", "FROM intake.applications"),
            "funding.py": ("UPDATE loan", "UPDATE intake.applications"),
            "servicing.py": ("FROM payment", "FROM servicing.payments"),
        }
        files = [{**f, "content": f["content"].replace(*replacements[f["path"]])}
                 if f["path"] in replacements else f for f in FILES]
        suite = LoanBrowserSuite()
        with patch("workflows.browser_qa._docker") as docker:
            result = suite.run(files)
        docker.assert_not_called()
        self.assertEqual(result["verdict"], "CHANGES_REQUIRED")
        self.assertEqual(sorted(check["owners"][0] for check in result["checks"]),
                         ["funding", "servicing", "web"])
        self.assertIn("unqualified", suite.delivery_issues("web", files)[0])
        self.assertEqual(suite.delivery_issues("intake", files), [])

    def test_literal_backslash_before_html_attribute_quotes_is_web_only(self):
        files = [{**f, "content": f["content"].replace(
            'name="role"', 'name=' + chr(92) * 2 + '"role' + chr(92) * 2 + '"')}
                 if f["path"] == "app.py" else f for f in FILES]
        suite = LoanBrowserSuite()
        with patch("workflows.browser_qa._docker") as docker:
            report = suite.run(files)
        docker.assert_not_called()
        self.assertEqual(report["verdict"], "CHANGES_REQUIRED")
        self.assertEqual(report["checks"][0]["owners"], ["web"])
        self.assertIn("literal backslashes", report["checks"][0]["reason"])
        self.assertEqual(suite.delivery_issues("web", FILES), [])

    @skipUnless(os.environ.get("LAB_TEST_BROWSER_QA") == "1", "isolated Chromium images not requested")
    def test_missing_visible_contract_fields_are_web_only_not_a_submission_failure(self):
        files = [{**f, "content": f["content"].replace('id="status"', 'id="different"')}
                 if f["path"] == "app.py" else f for f in FILES]
        report = LoanBrowserSuite().run(files)
        observation = report["checks"][0]
        self.assertEqual(report["verdict"], "CHANGES_REQUIRED")
        self.assertEqual(observation["owners"], ["web"])
        self.assertIn("borrower draft view", observation["reason"])
        self.assertIn("IDs status, balance-cents, and payment-count", observation["reason"])

    @skipUnless(os.environ.get("LAB_TEST_BROWSER_QA") == "1", "isolated Chromium images not requested")
    def test_correct_status_and_balance_with_labels_route_only_to_web(self):
        files = [{**f, "content": f["content"].replace('id="status">', 'id="status">Status: ')
                  .replace('id="balance-cents">', 'id="balance-cents">Balance: ')}
                 if f["path"] == "app.py" else f for f in FILES]
        report = LoanBrowserSuite().run(files)
        observation = report["checks"][0]
        self.assertEqual(report["verdict"], "CHANGES_REQUIRED")
        self.assertEqual(observation["owners"], ["web"])
        self.assertIn("field text includes labels", observation["reason"])
        self.assertIn("borrower draft view", observation["reason"])

    @skipUnless(os.environ.get("LAB_TEST_BROWSER_QA") == "1", "isolated Chromium images not requested")
    def test_misread_status_tuple_is_distinct_from_missing_markup(self):
        files = [{**f, "content": f["content"].replace('id="status">{status}', 'id="status">1')}
                 if f["path"] == "app.py" else f for f in FILES]
        report = LoanBrowserSuite().run(files)
        observation = report["checks"][0]
        self.assertEqual(report["verdict"], "CHANGES_REQUIRED")
        self.assertIn("read the third field", observation["reason"])
        self.assertIn("borrower draft view", observation["reason"])

    @skipUnless(os.environ.get("LAB_TEST_BROWSER_QA") == "1", "isolated Chromium images not requested")
    def test_wrong_submit_label_is_web_only_without_reopening_intake(self):
        files = [{**f, "content": f["content"].replace('"Submit application"', '"Submit"')}
                 if f["path"] == "app.py" else f for f in FILES]
        report = LoanBrowserSuite().run(files)
        observation = report["checks"][0]
        self.assertEqual(report["verdict"], "CHANGES_REQUIRED")
        self.assertEqual(observation["owners"], ["web"])
        self.assertIn("exact accessible name", observation["reason"])
        self.assertIn("borrower submits draft", observation["reason"])

    @skipUnless(os.environ.get("LAB_TEST_BROWSER_QA") == "1", "isolated Chromium images not requested")
    def test_payment_redirect_without_commit_reports_persistence_not_submission(self):
        files = [{**f, "content": f["content"].replace(
            'servicing.pay(db, fields["payment_id"][0], int(fields["amount_cents"][0]))',
            'servicing.pay(db, fields["payment_id"][0], int(fields["amount_cents"][0]))\n                db.rollback()')}
            if f["path"] == "app.py" else f for f in FILES]
        result = LoanBrowserSuite().run(files)
        self.assertEqual(result["verdict"], "CHANGES_REQUIRED", result)
        self.assertIn("staff payment persistence", result["checks"][0]["reason"])
        self.assertIn("Commit the caller's successful SQLite transaction", result["checks"][0]["reason"])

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

    def test_pm_splits_stalled_handoff_repair_to_another_roster_agent(self):
        self.simulate(True, restaff=True)

    def test_browser_repair_retries_on_proven_forward_progress(self):
        self.simulate(True, repair_ranks=[11, 24], expected_qa="PASS")

    def test_integration_repair_validates_ownership_before_checkpoint_and_retries(self):
        import sqlite3
        from contextlib import closing
        from team_agents.run_checkpoint import RunCheckpoint

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "checkpoint.sqlite3"
            checkpoint = RunCheckpoint(db, str(uuid4()))
            self.simulate(True, repair_ranks=[25], repair_paths="corrected", checkpoint=checkpoint)
            with closing(sqlite3.connect(db)) as connection:
                states = connection.execute("SELECT state FROM crew_calls WHERE stage = ? ORDER BY id",
                                            ("web: integration repair",)).fetchall()
                self.assertEqual(states, [("reserved",), ("done",)])

    def test_repeated_wrong_ownership_keeps_the_last_independently_checked_files(self):
        self.simulate(True, repair_ranks=[25], repair_paths="wrong", expected_qa="CHANGES_REQUIRED")

    def test_unchanged_repair_keeps_the_original_failure_and_skips_retest(self):
        self.simulate(True, repair_ranks=[11], expected_qa="CHANGES_REQUIRED", unchanged_repair=True)

    def test_browser_repair_stops_when_observation_does_not_advance(self):
        self.simulate(True, repair_ranks=[11, 11, 24], expected_qa="CHANGES_REQUIRED")

    def test_browser_retains_best_exact_candidate_after_regression(self):
        self.simulate(True, repair_ranks=[47, 71, 0], expected_qa="CHANGES_REQUIRED")

    def test_trusted_restart_markers_increase_repair_progress(self):
        from workflows.browser_qa import STEPS
        observations = [
            ("staff sign-in after restart", "diagnostic:login-post"),
            ("staff sign-in after restart", "persisted balance after restart"),
            ("staff sign-in after restart", "persisted balance after restart", "payment replay after restart"),
        ]
        for markers, rank in zip(observations, (202, 235, 255)):
            def docker(*args, **kwargs):
                if args[0] == "image":
                    return 0, "sha256:" + "1" * 64
                if "--entrypoint" in args and "node" in args:
                    before = args[-1] == "before"
                    return (0 if before else 1), "\n".join(
                        ("browser started", *(STEPS["before"] if before else markers)))
                return 0, ""

            with self.subTest(markers=markers), patch("workflows.browser_qa._docker", side_effect=docker):
                report = LoanBrowserSuite().run(FILES)
                self.assertEqual(report["verdict"], "CHANGES_REQUIRED")
                self.assertEqual(report["browser_progress"], rank)

    @skipUnless(os.environ.get("LAB_TEST_BROWSER_QA") == "1", "isolated Chromium images not requested")
    def test_real_browser_rollback_preserves_funded_state_with_private_host_umask(self):
        from team_agents.candidate_store import candidate_digest
        suite = LoanBrowserSuite()
        replacement = [{**f, "content": f["content"] + "\n# distinct replacement release\n"}
                       if f["path"] == "app.py" else f for f in FILES]
        prior_umask = os.umask(0o077)
        try:
            report = suite.rehearse_rollback(FILES, replacement)
        finally:
            os.umask(prior_umask)
        self.assertTrue(report["rollback_verified"], report)
        self.assertEqual(report["completed_releases"],
                         [candidate_digest(FILES), candidate_digest(replacement), candidate_digest(FILES)])
        with self.assertRaisesRegex(ValueError, "two distinct releases"):
            suite.rehearse_rollback(FILES, FILES)

    @skipUnless(os.environ.get("LAB_TEST_BROWSER_QA") == "1", "isolated Chromium images not requested")
    def test_recovery_drill_preserves_independent_work_and_finishes_browser_qa(self):
        from contextlib import closing
        import sqlite3
        from team_agents.run_checkpoint import RunCheckpoint

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "checkpoint.sqlite3"
            checkpoint = RunCheckpoint(db, str(uuid4()))
            self.simulate(True, use_browser=True, checkpoint=checkpoint, restaff=True, inject_timeout=True)
            with closing(sqlite3.connect(db)) as connection:
                rows = connection.execute("SELECT COUNT(*) FROM crew_calls WHERE stage = ?", ("intake: design",))
                self.assertEqual(rows.fetchone(), (2,))
                rows = connection.execute("SELECT COUNT(*) FROM crew_calls WHERE stage = ?", ("funding: design",))
                self.assertEqual(rows.fetchone(), (1,))
            self.assertEqual([e["status"] for e in checkpoint.handoff_events()
                              if e["id"].startswith("handoff:")],
                             ["open", "revised", "reopened", "revised", "verified"])

    def test_web_crew_resolves_staff_only_conflict_and_delivers_entry_point_before_qa(self):
        self.simulate(True, broken_web=True)

    def test_web_plan_repairs_new_access_contradiction_after_fixing_balance(self):
        self.simulate(True, broken_web="two")

    def test_servicing_repairs_missing_schema_before_web_consumes_its_files(self):
        self.simulate(True, servicing_schema="repair")

    def test_delivery_repair_continues_when_an_exact_path_fix_exposes_next_schema_defect(self):
        self.simulate(True, servicing_schema="progress")

    def test_missing_schema_defers_only_dependent_build_and_never_starts_qa(self):
        self.simulate(True, servicing_schema="broken")

    def test_missing_required_entry_point_stays_owned_by_web_and_blocks_qa(self):
        self.simulate(True, broken_web=True, missing_app=True)

    @skipUnless(importlib.util.find_spec("flask"), "Flask not installed")
    def test_verified_handoff_replays_without_spending_another_model_call(self):
        from team_agents.run_checkpoint import RunCheckpoint
        from test_webapp import _import_webapp
        web = _import_webapp()
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "checkpoint.db"
            run_id = str(uuid4())
            checkpoint = RunCheckpoint(db, run_id)
            first = web.WebIO()
            first.restore_handoffs(checkpoint)
            self.simulate(True, checkpoint=checkpoint, record=first.post_board)
            saved = checkpoint.saved()
            self.assertGreater(saved, 0)
            reopened = RunCheckpoint(db, run_id)
            resumed = web.WebIO()
            resumed.restore_handoffs(reopened)
            self.simulate(True, checkpoint=reopened, record=resumed.post_board, replay=True)
            self.assertEqual(reopened.saved(), saved)
            self.assertEqual(resumed.workboard, first.workboard)
            self.assertEqual([e["status"] for e in reopened.handoff_events()
                              if e["id"].startswith("handoff:")], ["open", "revised", "verified"])

    @skipUnless(importlib.util.find_spec("flask"), "Flask not installed")
    def test_resume_after_interruption_between_repair_and_verification(self):
        from team_agents.run_checkpoint import RunCheckpoint
        from test_webapp import _import_webapp
        web = _import_webapp()

        class Interrupted(Exception):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "checkpoint.db"
            run_id = str(uuid4())
            checkpoint = RunCheckpoint(db, run_id)
            original = web.WebIO()
            original.restore_handoffs(checkpoint)

            def interrupt_after_repair(item):
                original.post_board(item)
                if item["status"] == "revised":
                    raise Interrupted()

            with self.assertRaises(Interrupted):
                self.simulate(True, checkpoint=checkpoint, record=interrupt_after_repair)
            reopened = RunCheckpoint(db, run_id)
            resumed = web.WebIO()
            resumed.restore_handoffs(reopened)
            self.assertEqual([e["status"] for e in reopened.handoff_events()], ["open", "revised"])
            self.simulate(True, checkpoint=reopened, record=resumed.post_board, replay="interrupted")
            self.assertEqual([e["status"] for e in reopened.handoff_events()
                              if e["id"].startswith("handoff:")], ["open", "revised", "verified"])

    def test_stalled_artifact_delivery_can_be_reassigned_without_touching_other_crews(self):
        self.simulate(True, servicing_schema="broken", delivery_rescue="fixed")

    def test_alternate_owned_delivery_cannot_publish_peer_files(self):
        self.simulate(True, servicing_schema="broken", delivery_rescue="foreign")

    def simulate(self, accept, *, use_browser=False, checkpoint=None, record=None, replay=False,
                 broken_web=False, missing_app=False, restaff=False,
                 repair_ranks=None, expected_qa="PASS", inject_timeout=False, servicing_schema=None, repair_paths=None,
                 delivery_rescue=None, unchanged_repair=False):
        suite = LoanBrowserSuite()
        events, board, assignments, alternate_builders = [], [], {}, []
        emitted, intake_deadlines = [], []
        timeline = []
        funding_finished = Event()

        def progress(stage, status, _):
            timeline.append((stage, status))
            if stage == "funding: design" and status == "done":
                funding_finished.set()
        def assign(label, role, _profile):
            assignments[label] = role

        def decide(_, task, *, stage, **kwargs):
            events.append(stage)
            if inject_timeout and stage == "intake: design":
                from plan_release import LocalInferenceTimeout
                intake_deadlines.append(kwargs["timeout"])
                if len(intake_deadlines) == 1:
                    self.assertTrue(funding_finished.wait(5), "Independent Funding design did not finish.")
                    raise LocalInferenceTimeout("Injected local read timeout.")
            if (replay and " handoff" in stage
                    and not (replay == "interrupted" and stage.endswith(" after repair"))):
                self.fail(f"Checkpoint should reuse the completed handoff call: {stage}")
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
                elif phase == "adopt pinned sample contract":
                    self.assertIn("shared_contract", task)
                    self.assertIn("writable isolated volume", task)
                    self.assertNotIn("previous_own_design", task)
                    self.assertNotIn("draft interface", task)
                    result = {"interface": "Use the pinned interface.", "plan": "Build", "blockers": []}
                elif phase == "verify funding handoff":
                    result = {"usable": False, "reason": "Funding did not publish opening principal."}
                elif phase == "repair handoff for servicing":
                    self.assertIn("Funding did not publish opening principal.", task)
                    result = {"interface": "Read opening principal from release ledger or return None.",
                              "plan": "Implement funding.opening_principal(db, application_id)"}
                elif phase == "verify funding handoff after repair":
                    self.assertIn("Read opening principal from release ledger", task)
                    result = {"usable": accept and not restaff,
                              "reason": "The repaired proposal must name the authoritative function."}
                elif phase == "staff handoff recovery for servicing":
                    payload = json.loads(task[task.index("{"):])
                    eligible = payload["eligible_agents"]
                    self.assertNotIn("architect", eligible)
                    self.assertNotIn("qa", eligible)
                    result = {"agent": "implementer", "reason": "Implementation handoff experience."}
                elif phase == "alternate handoff repair for servicing":
                    self.assertEqual(assignments[stage], "implementer")
                    result = {"interface": "funding.opening_principal(db, application_id) reads the release ledger.",
                              "plan": "Publish the authoritative funding read."}
                elif phase == "verify funding handoff after staffing recovery":
                    self.assertEqual(assignments[stage], "architect")
                    self.assertIn("funding.opening_principal", task)
                    result = {"usable": True, "reason": "Consumer checked the revised function."}
                elif phase == "verify acceptance contract":
                    usable = not broken_web or "Borrower submits her own draft." in task
                    reason = "The web draft requires staff for borrower submission."
                    if broken_web == "two":
                        if "Other borrower is denied." in task:
                            usable, reason = True, "Plan and interface agree."
                        elif usable:
                            usable, reason = False, "The plan lets the other borrower read Avery’s application."
                        else:
                            reason = "Balance display before funding must be zero."
                    result = {"usable": usable, "reason": reason}
                elif phase == "repair acceptance contract":
                    self.assertIn("other borrower cannot view", task)
                    self.assertIn("Balance display" if broken_web == "two" else
                                  "requires staff for borrower submission", task)
                    result = {"interface": "Borrower submits her own draft.", "plan": "Implement app.py"}
                elif phase == "repair acceptance contract 2":
                    self.assertEqual(broken_web, "two")
                    self.assertIn("lets the other borrower read", task)
                    result = {"interface": "Borrower submits her own draft. Other borrower is denied.",
                              "plan": "Implement app.py. Normalize unfunded balances to zero."}
                elif phase == "build preview":
                    if feature == "web" and broken_web:
                        self.assertIn("Borrower submits her own draft.", task)
                        self.assertIn('"required_paths": ["app.py"]', task)
                        result = {"files": [{"path": "web/IMPLEMENTATION_BLOCKERS.md", "content": "No entry point."}]}
                    else:
                        content = (FIXTURE / PATHS[feature]).read_text()
                        if feature == "servicing" and servicing_schema:
                            content = content.replace("def init_schema(", "def other_schema(")
                        if feature == "web" and servicing_schema:
                            self.assertIn("servicing: deliver required artifacts", events)
                            self.assertIn("def init_schema(", json.loads(task[task.index("{"):])[
                                "dependency_files"]["servicing"][0]["content"])
                        path = "app.py" if feature == "servicing" and servicing_schema == "progress" else PATHS[feature]
                        result = {"files": [{"path": path, "content": content}]}
                elif phase.startswith("integration repair"):
                    self.assertEqual(feature, "web")
                    corrected = "prior_validation_error" in task
                    self.assertIn('"required_paths": ["app.py"]', task)
                    schema = kwargs["response_format"]["json_schema"]["schema"]
                    self.assertEqual(schema["properties"]["files"]["items"]["properties"]["path"]["enum"],
                                     ["app.py"])
                    if corrected and repair_paths:
                        self.assertIn("return exactly your saved owned paths: app.py", task)
                    file = "app.py" if not repair_paths or (corrected and repair_paths == "corrected") else "intake.py"
                    result = {"files": [{"path": file,
                               "content": (FIXTURE / "app.py").read_text() + ("" if unchanged_repair else f"# {phase}\n")}],
                              "requests": []}
                elif phase == "staff artifact delivery recovery":
                    self.assertEqual(feature, "servicing")
                    payload = json.loads(task[task.index("{"):])
                    self.assertTrue({"architect", "qa", "implementer"}.isdisjoint(payload["eligible_agents"]))
                    alternate_builders.append(next(iter(payload["eligible_agents"])))
                    result = {"agent": alternate_builders[-1], "reason": "Independent scoped repair."}
                elif phase == "alternate artifact delivery":
                    self.assertEqual(assignments[stage], alternate_builders[-1])
                    self.assertIn("servicing.py must define top-level init_schema(db)", task)
                    result = {"files": [{"path": "servicing.py" if delivery_rescue == "fixed" else "app.py",
                                         "content": (FIXTURE / "servicing.py").read_text()}]}
                elif phase.startswith("deliver required artifacts"):
                    if feature == "servicing" and servicing_schema:
                        first_path_fix = servicing_schema == "progress" and phase == "deliver required artifacts"
                        self.assertIn("Missing required: servicing.py" if first_path_fix else
                                      "servicing.py must define top-level init_schema(db)", task)
                        content = (FIXTURE / "servicing.py").read_text()
                        if servicing_schema == "broken" or first_path_fix:
                            content = content.replace("def init_schema(", "def other_schema(")
                        result = {"files": [{"path": "servicing.py", "content": content}]}
                    else:
                        self.assertEqual(feature, "web")
                        self.assertIn("Missing required: app.py", task)
                        result = {"files": [{"path": "README.md" if missing_app else "app.py",
                                             "content": (FIXTURE / "app.py").read_text()}]}
                else:
                    self.fail(stage)
            return json.dumps(result)

        def post(item):
            board.append(item)
            if inject_timeout and item["id"].startswith("handoff:"):
                checkpoint.record_handoff(item)
            if record:
                record(item)

        def ask(*_):
            self.fail("A technical handoff must not reach the operator")

        outcomes = [{"verdict": "CHANGES_REQUIRED", "browser_progress": rank,
                     "checks": [{"name": "Browser", "owners": ["web"], "status": "FAIL",
                                 "reason": "Fixture observation."}]} for rank in repair_ranks or []]
        outcomes.append({"verdict": "PASS", "checks": []})
        with (nullcontext() if use_browser else
              patch.object(suite, "run", side_effect=outcomes)) as runner:
            if missing_app or (servicing_schema == "broken" and delivery_rescue != "fixed"):
                error = "Missing required: app.py" if missing_app else "servicing.py must define"
                with self.assertRaisesRegex(ValueError, error):
                    run(BRIEF, decide=decide, approve=lambda *_: True, integration=suite,
                        emit=lambda *_: None, board=post, ask_operator=ask, progress=progress,
                        adaptive_staffing=bool(delivery_rescue), assignment=assign)
                runner.assert_not_called()
                if servicing_schema == "broken":
                    self.assertIn(("web: build preview", "deferred"), timeline)
                    self.assertNotIn("web: build preview", events)
                self.assertIn("intake: build preview", events)
                self.assertIn("funding: build preview", events)
            elif accept:
                result = run(BRIEF, decide=decide, approve=lambda *_: True, integration=suite,
                             emit=emitted.append, board=post, ask_operator=ask, checkpoint=checkpoint,
                             adaptive_staffing=restaff or bool(delivery_rescue), assignment=assign, progress=progress)
                self.assertEqual(result["verification"], expected_qa, result["integration_evidence"])
                if repair_paths:
                    self.assertEqual(events.count("web: integration repair"), 2)
                    self.assertEqual(runner.call_count, 1 if repair_paths == "wrong" else 2)
                    if repair_paths == "wrong":
                        self.assertIn("return exactly your saved owned paths", result["integration_evidence"][-1]["repair_blocker"])
                        initial_files = runner.call_args_list[0].args[0]
                        self.assertEqual(result["implementation_preview"]["files"], initial_files)
                elif unchanged_repair:
                    self.assertIn("web: integration repair", events)
                    self.assertEqual(runner.call_count, 1)
                    self.assertNotIn(("Integration QA retest", "running"), timeline)
                    self.assertEqual(result["implementation_preview"]["files"], runner.call_args.args[0])
                    self.assertEqual(len(result["integration_evidence"]), 1)
                    self.assertIn("unchanged files", result["retained_evidence"]["repair_blocker"])
                    self.assertFalse(any(item["id"] == "qa:Browser" and item["status"] == "revised"
                                         for item in board))
                elif repair_ranks:
                    self.assertIn(("Integration QA", "failed"), timeline)
                    self.assertIn(("Integration QA retest", "failed"), timeline)
                    if expected_qa == "PASS":
                        self.assertIn(("Integration QA retest 2", "done"), timeline)
                    second_repair = expected_qa == "PASS" or repair_ranks[1] > repair_ranks[0]
                    self.assertEqual(runner.call_count, 3 if second_repair else 2)
                    self.assertEqual("web: integration repair 2" in events, second_repair)
                    if expected_qa != "PASS":
                        evaluated = repair_ranks[:runner.call_count]
                        best = evaluated.index(max(evaluated))
                        self.assertEqual(result["retained_evidence"]["browser_progress"], max(evaluated))
                        self.assertEqual(result["implementation_preview"]["files"],
                                         runner.call_args_list[best].args[0])
                        self.assertEqual(len(result["integration_evidence"]), runner.call_count)
                if use_browser:
                    self.assertEqual(result["integration_evidence"][-1]["checks"][0]["status"], "PASS")
                if not replay:
                    self.assertLess(events.index("servicing: verify funding handoff after staffing recovery" if restaff
                                                 else "servicing: verify funding handoff after repair"),
                                    events.index("servicing: build preview"))
            else:
                with self.assertRaisesRegex(ValueError, "Required crew handoff"):
                    run(BRIEF, decide=decide, approve=lambda *_: True, integration=suite,
                        emit=lambda *_: None, board=post, ask_operator=ask, checkpoint=checkpoint,
                             adaptive_staffing=restaff or bool(delivery_rescue), assignment=assign, progress=progress)
                self.assertIn(("servicing: build preview", "deferred"), timeline)
                self.assertIn(("web: build preview", "deferred"), timeline)
                self.assertNotIn(("servicing: build preview", "running"), timeline)
                self.assertIn(("intake: build preview", "done"), timeline)
                self.assertNotIn("servicing: build preview", events)
                self.assertNotIn("web: build preview", events)
                self.assertIn("intake: build preview", events)
        self.assertEqual([item["status"] for item in board if item["id"].startswith("handoff:")],
                         (["open", "revised", "reopened", "revised", "verified"] if restaff
                          else ["open", "revised", "verified" if accept else "reopened"]))
        if servicing_schema:
            expected = {"repair": ["open", "verified"], "broken": ["open", "reopened"],
                        "progress": ["open", "revised", "verified"]}
            self.assertEqual([item["status"] for item in board if item["id"] == "delivery:servicing"],
                             (["open", "reopened", "verified"] if delivery_rescue == "fixed"
                              else expected[servicing_schema]))
            self.assertEqual("servicing: deliver required artifacts 2" in events, servicing_schema == "progress")
        if delivery_rescue:
            self.assertEqual(events.count("servicing: staff artifact delivery recovery"), 1)
            self.assertEqual("web: build preview" in events, delivery_rescue == "fixed")
        if inject_timeout:
            from workflows.feature_crews import MODEL_TIMEOUT_SECONDS, TIMEOUT_RETRY_SECONDS
            self.assertEqual(intake_deadlines, [MODEL_TIMEOUT_SECONDS, TIMEOUT_RETRY_SECONDS])
            self.assertEqual(events.count("funding: design"), 1)
            self.assertTrue(any("intake: design: Injected local read timeout." in line
                                and "Retrying this agent once" in line for line in emitted), emitted)
        if broken_web:
            self.assertEqual([item["status"] for item in board if item["id"] == "acceptance:web"],
                             ["open", "revised", "revised", "verified"] if broken_web == "two"
                             else ["open", "revised", "verified"])
            self.assertEqual([item["status"] for item in board if item["id"] == "delivery:web"],
                             ["open", "reopened" if missing_app else "verified"])
            if not missing_app:
                self.assertTrue(any(f["path"] == "app.py"
                                    for f in result["implementation_preview"]["files"]))
                self.assertIn("app.py", {f["path"] for f in runner.call_args.args[0]})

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

        bad_login = [{**f, "content": f["content"].replace(
            'self.respond(303, headers=(("Location", APP), ("Set-Cookie", f"sid={token}; Path=/; HttpOnly")))',
            'self.send_header("Set-Cookie", f"sid={token}; Path=/; HttpOnly")\n'
            '            self.respond(303, headers=(("Location", APP),))')}
            if f["path"] == "app.py" else f for f in FILES]
        self.assertNotEqual(candidate_digest(FILES), candidate_digest(bad_login))
        login_failure = suite.run(bad_login)
        self.assertEqual(login_failure["verdict"], "CHANGES_REQUIRED", login_failure)
        self.assertEqual(login_failure["checks"][0]["owners"], ["web"])
        self.assertIn("did not receive a valid POST /login response", login_failure["checks"][0]["reason"])

        broken_read = [{**f, "content": f["content"].replace(
            "balance, count = servicing.balance(db)", "raise RuntimeError('fixture read failed')")}
            if f["path"] == "app.py" else f for f in FILES]
        read_failure = suite.run(broken_read)
        self.assertEqual(read_failure["verdict"], "CHANGES_REQUIRED", read_failure)
        observation = read_failure["checks"][0]
        self.assertEqual(observation["owners"], ["servicing", "web"])
        self.assertIn("POST /login redirected correctly", observation["reason"])
        self.assertNotIn("fixture read failed", observation["reason"])
