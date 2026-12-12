import importlib.util
from collections import Counter
from html.parser import HTMLParser
from io import BytesIO
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from threading import Barrier, Event
from unittest import TestCase, skipIf, skipUnless
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4
from zipfile import ZipFile

from examples.loan_crew_pilot import BRIEF as LOAN_BRIEF, CHECKS as LOAN_CHECKS
from loan_crew_fixture import PEER_ANSWER, PEER_RECHECK, LoanModel
from team_agents.project_history import ProjectHistory
from team_agents.profiles import load_profiles, read_profile
from team_agents.qa_verify import runtime_problem
from team_agents.run_checkpoint import RunLease
from workflows import feature_crews
from test_webapp import _import_webapp

ROOT = Path(__file__).resolve().parents[1]
LOAN = {"workflow": "feature-crews", "example": "loan-crew-pilot", "autonomous": True}


def download_summary(data):
    with ZipFile(BytesIO(data)) as archive:
        evidence = json.loads(archive.read("verification.json"))
        return (archive.read("QA-STATUS.txt").decode().split("\n")[0], evidence["verdict"],
                archive.read("candidate-sha256.txt").decode().strip() == evidence["candidate_digest"])


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class WebFeatureCrewTests(TestCase):
    def test_redesigned_workspace_preserves_workboard_and_resume(self):
        class PageIDs(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = Counter()
                self.views = {}
                self.sections = []
                self.parents = {}
                self.details = []
                self.inside_details = {}

            def handle_starttag(self, tag, attrs):
                attributes = dict(attrs)
                element_id = attributes.get("id")
                if "data-workspace-view" in attributes:
                    self.views[element_id] = "hidden" in attributes
                if tag == "section":
                    self.sections.append(element_id)
                if tag == "details":
                    self.details.append(element_id)
                if element_id:
                    self.ids[element_id] += 1
                    self.parents[element_id] = tuple(self.sections)
                    self.inside_details[element_id] = tuple(self.details)

            def handle_endtag(self, tag):
                if tag == "section":
                    self.sections.pop()
                if tag == "details":
                    self.details.pop()

        client = _import_webapp().app.test_client()
        home = client.get("/")
        self.assertEqual(home.status_code, 200)
        html = home.get_data(as_text=True)
        page = PageIDs()
        page.feed(html)
        for element_id in ("main", "workspace-empty", "run-results", "agent-list",
                           "start", "gatebar", "workboard", "workboard-list", "history", "log-details"):
            self.assertEqual(page.ids[element_id], 1, element_id)
        self.assertFalse([key for key, count in page.ids.items() if count > 1])
        self.assertEqual(page.views, {"new-project": False, "current-run": True,
                                      "decisions": True, "history": True, "log-details": True})
        self.assertEqual(page.parents["start"], ("new-project",))
        self.assertEqual(page.parents["example"], ("new-project",))
        self.assertEqual(page.inside_details["example"], ())
        self.assertEqual(page.inside_details["integration-checks"], ("advanced-settings",))
        self.assertNotIn("workflow", page.ids)
        self.assertNotIn("output_dir", page.ids)
        self.assertNotIn("keep_retrying", page.ids)
        self.assertNotIn("Feature crews (experimental)", html)
        self.assertEqual(page.parents["agent-list"], ("current-run", "run-results"))
        self.assertEqual(page.parents["gatebar"], ())
        self.assertIn('data-run-view="workboard"', html)
        self.assertIn('id="inbox-nav-count"', html)
        self.assertIn("fetch('/resume'", html)
        with client.get("/static/app.css") as css:
            self.assertEqual(css.status_code, 200)
            self.assertIn(".workboard-panel", css.get_data(as_text=True))

    def wait(self, client, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = client.get("/state").get_json()
            if predicate(state):
                return state
            time.sleep(.01)
        self.fail(f"Run did not reach expected state: {state}")

    def test_sample_check_download_only_serves_bundled_suites(self):
        client = _import_webapp().app.test_client()
        example = client.get("/samples/loan-crew-pilot/checks.json")
        self.assertEqual(example.status_code, 200)
        self.assertEqual(example.get_json(), LOAN_CHECKS)
        self.assertIn("attachment", example.headers["Content-Disposition"])
        self.assertEqual(client.get("/samples/reading-list/checks.json").status_code, 404)
        self.assertEqual(client.get("/samples/not-an-example/checks.json").status_code, 404)

    def test_explicit_web_backlog_reaches_staffing_without_model_planning(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None),
              patch.object(web, "ask_role", side_effect=ValueError("Stop at staffing")) as ask):
            client = web.app.test_client()
            response = client.post("/start", json={
                "goal": "# Demo\n## Backlog and crew boundaries\n1. draft: Save and reopen a draft.",
                "workflow": "feature-crews", "autonomous": True,
            })
            self.assertEqual(response.status_code, 200)
            state = self.wait(client, lambda s: s["done"])
            ask.assert_called_once()
            self.assertEqual(ask.call_args.kwargs["stage"], "Feature crew staffing")
            self.assertIn("Save and reopen a draft.", ask.call_args.args[1])
            stages = {stage["name"]: stage for stage in state["stages"]}
            self.assertEqual(stages["Product backlog"]["status"], "done")
            self.assertNotIn("agent", stages["Product backlog"])
            self.assertEqual(stages["Product backlog"]["executor"], "orchestrator")
            self.assertEqual(stages["Feature crew staffing"]["agent"]["id"], "project_manager")

    def test_custom_brief_shows_parallel_workers_and_crew_messages_then_keeps_mode_on_retry(self):
        web = _import_webapp()
        ids = ("storage", "usage")
        parallel = Barrier(2)
        both_building = Event()
        finish_builds = Event()

        def ask(_, request, *, stage, **kwargs):
            if stage == "Product backlog":
                data = {"epics": [{"title": "Notes", "features": [
                    {"id": f, "title": f, "acceptance": ["works"], "depends_on": []} for f in ids]}]}
            elif stage == "Feature crew staffing":
                data = {"crews": [{"feature": f, "lead": "architect", "critic": "qa",
                                   "builder": "implementer"} for f in ids]}
            else:
                feature, _, phase = stage.partition(": ")
                if phase == "design":
                    data = {"interface": "initial", "plan": "Build"}
                elif phase == "cross-crew challenge":
                    data = {"findings": [{"target": "storage", "concern": "Return a stable ID"}]
                            if feature == "usage" else []}
                elif phase == "reply and revise":
                    data = {"interface": "stable ID", "plan": "Revised", "blockers": [],
                            "requests": [{"target": "storage", "concern": "Add an ID lookup"}]
                            if feature == "usage" else [],
                            "answers": [{"finding_id": "usage:1", "answer": "Will return the ID"}]
                            if feature == "storage" else []}
                elif phase == "answer crew requests 1":
                    data = {"interface": "lookup(id)", "plan": "Add a lookup", "blockers": [],
                            "requests": [], "answers": {"followup:1:usage:1": "Use lookup(id)"}}
                elif phase == "recheck crew requests 1":
                    data = {"verified": ["followup:1:usage:1"], "requests": []}
                elif phase == "build preview":
                    parallel.wait(timeout=4)
                    both_building.set()
                    if not finish_builds.wait(timeout=4):
                        raise AssertionError("Test did not release the parallel builders")
                    data = {"files": [{"path": f"{feature}.py", "content": "pass"}]}
                else:
                    raise AssertionError(stage)
            return json.dumps(data)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None) as preflight,
              patch.object(web, "ask_role", side_effect=ask),
              patch.object(feature_crews, "load_profiles") as load_roster,
              patch.object(web, "ManagedRelease") as sequential):
            named_profile = Path(tmp) / "implementer.md"
            named_profile.write_text("# Software Builder\n\n## Name\nTaylor\n\n## Goal\nBuild it.")
            load_roster.return_value = {**load_profiles(), "implementer": read_profile(named_profile)}
            client = web.app.test_client()
            page = client.get("/").get_data(as_text=True)
            self.assertIn("workflow: 'feature-crews'", page)
            self.assertIn('value="loan-crew-pilot"', page)
            reply = client.post("/start", json={"goal": "Build notes", "workflow": "feature-crews",
                                               "autonomous": True})
            self.assertEqual(reply.status_code, 200)
            preflight.assert_called_once_with(verify=False)
            try:
                self.assertTrue(both_building.wait(timeout=4))
                active = client.get("/state").get_json()["stages"]
                builders = [s for s in active if s["status"] == "running"]
                self.assertEqual({s["name"] for s in builders},
                                 {"storage: build preview", "usage: build preview"})
                for stage in builders:
                    self.assertEqual(stage["agent"], {
                        "id": "implementer", "name": "Taylor", "role": "Software Builder",
                    })
            finally:
                finish_builds.set()
            state = self.wait(client, lambda s: s["done"])
            self.assertEqual((state["workflow"], state["outcome"], state["verification"]),
                             ("feature-crews", "completed", "NOT_RUN"))
            stages = {s["name"]: s for s in state["stages"]}
            self.assertIn("storage", stages["Feature dependencies and build waves"]["output"])
            self.assertNotIn("agent", stages["Feature dependencies and build waves"])
            for name in ("Feature dependencies and build waves", "Combined implementation preview"):
                self.assertEqual(stages[name]["executor"], "orchestrator")
                self.assertNotIn("agent", stages[name])
            self.assertNotIn("executor", stages["Product backlog"])
            self.assertIn("agent", stages["Product backlog"])
            self.assertEqual(stages["usage: design"]["agent"], {
                "id": "architect", "name": "", "role": load_profiles()["architect"].role,
            })
            self.assertEqual(stages["usage: cross-crew challenge"]["agent"]["id"], "qa")
            self.assertEqual(stages["storage: answer crew requests 1"]["agent"]["id"], "architect")
            self.assertIn("Return a stable ID", stages["usage: cross-crew challenge"]["output"])
            self.assertIn("Will return the ID", stages["storage: reply and revise"]["output"])
            self.assertIn("Use lookup(id)", stages["storage: answer crew requests 1"]["output"])
            self.assertEqual(stages["usage: recheck crew requests 1"]["status"], "done")
            for f in ids:
                self.assertEqual(stages[f"{f}: build preview"]["status"], "done")
            download = client.get(state["download_url"])
            self.assertEqual(download.status_code, 200)
            self.assertIn("-draft.zip", download.headers["Content-Disposition"])
            with ZipFile(BytesIO(download.data)) as archive:
                self.assertEqual(archive.read("project/storage.py"), b"pass")
                self.assertEqual(archive.read("project/usage.py"), b"pass")
                self.assertIn(b"NOT_RUN", archive.read("QA-STATUS.txt"))
            sequential.assert_not_called()
            self.assertEqual(client.post("/retry", json={"run_id": state["run_id"]}).status_code, 200)
            again = self.wait(client, lambda s: s["done"])
            self.assertEqual(again["verification"], "NOT_RUN")
            self.assertEqual(client.get(state["download_url"]).status_code, 200)
            # A new server has no in-memory run, but can still serve retained results.
            with patch.object(web, "run_state", {"io": None}):
                retained = client.get(state["download_url"])
                self.assertEqual(retained.status_code, 200)
                with ZipFile(BytesIO(retained.data)) as archive:
                    evidence = json.loads(archive.read("verification.json"))
                    self.assertEqual(evidence["verdict"], "NOT_RUN")
                    self.assertEqual(archive.read("candidate-sha256.txt").decode().strip(),
                                     evidence["candidate_digest"])
                old = next(p for p in client.get("/history").get_json()["projects"]
                           if p["id"] == state["run_id"])
                self.assertEqual(old["download_url"], state["download_url"])
            newest = client.get("/history").get_json()["projects"][0]
            self.assertEqual((newest["workflow"], newest["parent_id"]), ("feature-crews", state["run_id"]))

    def test_example_keeps_its_checker_and_uses_existing_stop_gate(self):
        web = _import_webapp()

        def feature_run(goal, *, integration, approve, **kwargs):
            self.assertIn("fictional loan application CLI", goal)
            self.assertEqual(integration.owners, {"draft", "submit", "status", "cli"})
            approve("Approve this backlog? [y/N] ")
            self.fail("Stopped gate should not return")

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None) as preflight,
              patch.object(web, "run_feature_crews", side_effect=feature_run)):
            client = web.app.test_client()
            self.assertEqual(client.post("/start", json={
                "workflow": "feature-crews", "example": "loan-crew-pilot"}).status_code, 200)
            state = self.wait(client, lambda s: s["pending_prompt"] is not None)
            preflight.assert_called_once_with(verify=True)
            self.assertEqual(client.post("/stop", json={"run_id": state["run_id"]}).status_code, 200)
            self.assertEqual(self.wait(client, lambda s: s["done"])["outcome"], "stopped")
            history = client.get("/history").get_json()["projects"][0]
            self.assertEqual(history["example"], "loan-crew-pilot")

    def test_rejects_unknown_example_and_preview_output_path(self):
        client = _import_webapp().app.test_client()
        for request in ({"example": "missing"}, {"example": "loan-crew-pilot", "goal": "other"},
                        {"goal": "anything", "output_dir": "/tmp"}):
            self.assertEqual(client.post("/start", json={
                "workflow": "feature-crews", **request}).status_code, 400)

    def test_custom_integration_checks_must_be_valid_and_cannot_override_an_example(self):
        web = _import_webapp()
        with patch.object(web, "start_run") as start:
            client = web.app.test_client()
            for body in (
                {"workflow": "feature-crews", "goal": "Anything", "integration_checks": []},
                {"workflow": "feature-crews", "goal": "Anything", "integration_checks": [{}]},
                {"workflow": "feature-crews", "goal": "Anything", "integration_checks": [
                    {"name": "Check", "owners": ["cli"], "invocations": [{}]}]},
                {"workflow": "feature-crews", "example": "loan-crew-pilot", "integration_checks": LOAN_CHECKS},
                {"workflow": "release", "goal": "Anything", "integration_checks": LOAN_CHECKS},
            ):
                self.assertEqual(client.post("/start", json=body).status_code, 400, body)
            start.assert_not_called()

    def test_retry_uses_the_saved_suite(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "start_run", return_value=(True, None)) as start):
            run_id = web.project_history.start(LOAN_BRIEF, "", workflow="feature-crews",
                                               integration_checks=LOAN_CHECKS)
            client = web.app.test_client()
            self.assertNotIn("integration_checks", client.get("/history").get_json()["projects"][0])
            self.assertEqual(client.post("/retry", json={"run_id": run_id}).status_code, 200)
            self.assertEqual(start.call_args.kwargs["integration_checks"], LOAN_CHECKS)

    def test_reads_history_created_before_mode_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, parent_id TEXT, brief TEXT, "
                           "output_root TEXT, autonomous INTEGER, auto_retry INTEGER, status TEXT, "
                           "run_path TEXT, created_at TEXT, updated_at TEXT)")
                db.execute("INSERT INTO runs VALUES ('old', NULL, 'brief', '', 0, 1, "
                           "'completed', NULL, 'now', 'now')")
            history = ProjectHistory(path)
            row = history.get("old")
            self.assertEqual((row["workflow"], row["example"], row["integration_checks"]),
                             ("release", None, None))
            self.assertEqual(history.get(history.retry("old"))["workflow"], "release")


    def test_download_requires_finished_candidate_and_labels_it_using_real_verdict(self):
        web = _import_webapp()
        io = web.WebIO()
        io.workflow = "feature-crews"
        url = f"/runs/{io.run_id}/download"
        with patch.object(web, "run_state", {"io": io}):
            client = web.app.test_client()
            io.project_files = (("src/example.py", "print('hello')"),)
            io.verification = "PASS"
            self.assertEqual(client.get(url).status_code, 404)
            io.done, io.outcome = True, "completed"
            # A bare model/UI verdict is not host verification evidence.
            response = client.get(url)
            self.assertIn("-draft.zip", response.headers["Content-Disposition"])
            io.evidence = {"verdict": "PASS", "candidate_digest": web.candidate_digest([
                {"path": p, "content": c} for p, c in io.project_files]), "checks": []}
            response = client.get(url)
            self.assertTrue(response.cache_control.no_store)
            self.assertIn("-verified.zip", response.headers["Content-Disposition"])
            with ZipFile(BytesIO(response.data)) as archive:
                self.assertIn(b"PASS", archive.read("QA-STATUS.txt"))
                self.assertEqual(archive.read("project/src/example.py"), b"print('hello')")
            io.verification, io.outcome = "CHANGES_REQUIRED", "failed"
            io.evidence = {**io.evidence, "verdict": "CHANGES_REQUIRED"}
            response = client.get(url)
            self.assertIn("-draft.zip", response.headers["Content-Disposition"])
            with ZipFile(BytesIO(response.data)) as archive:
                self.assertIn(b"unverified draft", archive.read("QA-STATUS.txt"))
            io.outcome = "stopped"
            self.assertEqual(client.get(url).status_code, 404)

    def test_download_rejects_nonportable_paths(self):
        web = _import_webapp()
        io = web.WebIO()
        io.done, io.outcome, io.workflow = True, "completed", "feature-crews"
        io.project_files = (("note:stream.txt", ""),)
        with patch.object(web, "run_state", {"io": io}):
            self.assertEqual(web.app.test_client().get(f"/runs/{io.run_id}/download").status_code, 422)

    def test_download_rejects_stale_pass_evidence_after_candidate_changes(self):
        web = _import_webapp()
        io = web.WebIO()
        io.done, io.outcome = True, "completed"
        original = [{"path": "main.py", "content": "print('first')"}]
        io.evidence = {"verdict": "PASS", "candidate_digest": web.candidate_digest(original), "checks": []}
        io.project_files = (("main.py", "print('changed')"),)
        with patch.object(web, "run_state", {"io": io}):
            response = web.app.test_client().get(f"/runs/{io.run_id}/download")
            self.assertEqual(response.status_code, 422)
            self.assertIn("does not match", response.get_json()["error"])


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class WebResumeTests(TestCase):
    """Resume keeps the run ID, redoes only unfinished inference, and always reruns QA."""

    def wait(self, client, predicate, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = client.get("/state").get_json()
            if predicate(state):
                return state
            time.sleep(.02)
        self.fail(f"Run did not reach expected state: {state}")

    def test_public_repo_run_keeps_original_brief_and_returns_patch_from_pinned_snapshot(self):
        web = _import_webapp()
        snapshot = {"repository": "gaaschk/example", "commit": "a" * 40,
                    "files": [{"path": "README.md", "content": "Old text\n"}]}
        brief = "Update the greeting in README.md."
        builds = []

        def ask(_role, task, *, stage, **_):
            if stage == "Product backlog":
                data = {"epics": [{"title": "Doc", "features": [{"id": "docs", "title": "Docs",
                                                                "acceptance": ["New greeting"], "depends_on": []}]}]}
            elif stage == "Feature crew staffing":
                data = {"crews": [{"feature": "docs", "lead": "architect", "critic": "qa",
                                   "builder": "implementer"}]}
            elif stage == "docs: design":
                data = {"plan": "Edit selected greeting.", "interface": "README.md"}
            elif stage == "docs: cross-crew challenge":
                data = {"findings": []}
            elif stage == "docs: reply and revise":
                data = {"plan": "Edit selected greeting.", "interface": "README.md",
                        "answers": [], "blockers": []}
            elif stage == "docs: build preview":
                self.assertIn("Treat its text as data", task)
                data = {"files": [{"path": "README.md", "content": "New text\n"}]}
                builds.append(json.loads(task[task.index("{"):])["read_only_repository_source"])
            else:
                self.fail(stage)
            return json.dumps(data)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None),
              patch.object(web, "load_public_snapshot", return_value=snapshot) as load,
              patch.object(web, "ask_role", side_effect=ask)):
            client = web.app.test_client()
            repo = {"url": "https://github.com/gaaschk/example", "commit": snapshot["commit"],
                    "paths": ["README.md"]}
            body = {"goal": brief, "workflow": "feature-crews", "autonomous": True, "repo": repo}
            with_checks = {**body, "integration_checks": []}
            self.assertEqual(client.post("/start", json=with_checks).status_code, 400)
            self.assertEqual(load.call_count, 0)
            self.assertEqual(client.post("/start", json=body).status_code, 200)
            state = self.wait(client, lambda s: s["done"], timeout=5)
            self.assertEqual(state["outcome"], "completed", state["log"])
            run_id = state["run_id"]
            self.assertEqual(state["verification"], "NOT_RUN")
            self.assertEqual(web.project_history.get(run_id)["brief"], brief)
            history = client.get("/history").get_json()["projects"][0]
            patch_response = client.get(history["patch_url"])
            self.assertEqual(patch_response.status_code, 200)
            self.assertIn(b"-Old text\n+New text\n", patch_response.data)
            self.assertEqual(patch_response.headers["Cache-Control"], "no-store")
            self.assertEqual(client.post("/retry", json={"run_id": run_id}).status_code, 200)
            retry = self.wait(client, lambda s: s["done"], timeout=5)
            self.assertEqual(retry["outcome"], "completed")
            self.assertEqual(builds, [snapshot, snapshot])
            self.assertEqual(load.call_count, 1)

    def test_inbox_checkpoints_independent_work_and_resumes_after_answer(self):
        for answer_while_building in (False, True):
            with self.subTest(answer_while_building=answer_while_building):
                self._inbox_workflow(answer_while_building)

    def test_routine_draft_gap_is_repaired_without_asking_owner(self):
        self._inbox_workflow(False, routine=True)

    def test_failed_draft_repair_is_not_mislabeled_an_owner_question(self):
        self._inbox_workflow(False, routine=True, repair_fails=True)

    def test_post_triage_adoption_blocker_gets_a_concrete_contract_repair(self):
        self._inbox_workflow(False, routine=True, recovery=True)

    def test_resume_reopens_repair_without_replaying_completed_triage(self):
        self._inbox_workflow(False, routine=True, repair_fails=True, resume_repair=True)

    def test_product_review_returns_coordination_questions_to_crews(self):
        self._inbox_workflow(False, routine=True, review_routine=True)

    def test_fixed_sample_never_parks_for_a_model_proposed_coordination_question(self):
        self._inbox_workflow(False, routine=True, review_routine=True, fixed_scope=True)

    def test_return_to_crews_reuses_work_and_keeps_genuine_product_question(self):
        self._inbox_workflow(False, legacy=True)

    def test_return_to_crews_can_finish_without_any_owner_answer(self):
        self._inbox_workflow(False, legacy=True, legacy_resolves=True)

    def test_failed_legacy_review_keeps_the_original_question_open(self):
        self._inbox_workflow(False, legacy=True, legacy_review_fails=True)

    def _inbox_workflow(self, answer_while_building, *, routine=False, repair_fails=False,
                        recovery=False, resume_repair=False, review_routine=False,
                        legacy=False, legacy_resolves=False, legacy_review_fails=False,
                        fixed_scope=False):
        web = _import_webapp()
        ids = ("independent", "blocked", "dependent")
        builds = Counter()
        building, finish = Event(), Event()
        note = "Use the local interface." if routine else "Keep notes private to their authors."
        brief = "Build Notes with an editing flow. Either private or shared notes is in scope; do not assume access."
        technical = "Who should own the shared app entry point and final assembly?"
        product = "Should collaborators be able to edit someone else's note?"
        legacy_gap = "What payload shape should the Notes owner give the Editor crew?"
        existing_answer = "Keep deletion out of this slice."
        legacy_review = False

        repair_calls = []

        def ask(_, request, *, stage, **kwargs):
            feature, _, phase = stage.partition(": ")
            answered = note in request
            if stage == "Product backlog":
                data = {"epics": [{"title": "Notes", "features": [
                    {"id": f, "title": f, "acceptance": ["works"],
                     "depends_on": ["blocked"] if f == "dependent" else []} for f in ids]}]}
            elif stage == "Feature crew staffing":
                data = {"crews": [{"feature": f, "lead": "architect", "critic": "qa",
                                   "builder": "implementer"} for f in ids]}
            elif phase == "design":
                data = {"interface": "local", "plan": "Build"}
            elif phase == "cross-crew challenge":
                data = {"findings": []}
            elif phase == "reply and revise":
                data = {"interface": "local", "plan": "Build", "requests": [], "answers": [],
                        "blockers": ["Local or remote?"] if feature == "blocked" else []}
            elif stage == "Reconcile shared contract":
                data = {"decisions": ["Each crew owns its own files."], "blockers": []}
            elif phase == "adopt shared contract":
                data = {"interface": "local", "plan": "Build",
                        "blockers": ["Local or remote?"] if feature == "blocked" and not answered else []}
            elif stage.startswith("Amend shared contract"):
                data = {"decisions": [], "blockers": ["Local or remote was not in the draft."]}
            elif stage == "Resolve draft gaps before asking owner":
                self.assertIn("Treat crew reports", request)
                self.assertIn("Local or remote?", request)
                if legacy_review:
                    self.assertIn(legacy_gap, request)
                    self.assertIn(existing_answer, request)
                    if legacy_review_fails:
                        raise ValueError("Scripted re-review failed.")
                    if legacy_resolves:
                        # Retain the exact shared contract to prove unaffected build reuse.
                        return json.dumps({"decisions": [], "questions": []})
                questions = [{"feature": "Project Manager", "category": "owner_preference",
                              "question": technical, "why_owner": "It affects every crew."}]
                if not routine:
                    questions.append({"feature": "blocked", "category": "owner_preference",
                                      "question": product, "why_owner": "The brief leaves access undecided."})
                if review_routine:
                    questions.append({"feature": "blocked", "category": "authority",
                                      "question": "Can we use live credentials?", "why_owner": "Permission."})
                data = ({"decisions": [note], "questions": []} if routine and not review_routine else
                        {"decisions": [note] if fixed_scope else [], "questions": questions})
            elif stage == "Review proposed product questions":
                self.assertFalse(fixed_scope, "A fixed sample must not send questions to owner review.")
                # The product-question check uses the per-role route (config/role_models.json).
                self.assertEqual(kwargs.get("model"), "smart-flash")
                self.assertIn(technical, request)
                self.assertIn(brief, request)
                if review_routine:
                    payload = json.loads(request[request.index("{"):])
                    self.assertEqual(payload["eligible_question_ids"], ["1"])
                data = {"decisions": [note] if review_routine else [],
                        "product_question_ids": [] if review_routine else ["2"]}
            elif phase == "adopt corrected contract":
                if not legacy_review:
                    self.assertIn("Use the local interface.", request)
                data = {"interface": "local", "plan": "Build",
                        "blockers": ["Missing authoritative opening principal"]
                        if (repair_fails or recovery) and feature == "blocked" else []}
            elif stage == "Repair corrected shared contract":
                repair_calls.append(request)
                self.assertIn("Missing authoritative opening principal", request)
                self.assertIn("Use the local interface.", request)
                self.assertIn("crew_designs", request)
                data = {"decisions": ["Funding writes opening principal in the release ledger entry."]
                        if recovery or (resume_repair and len(repair_calls) == 2)
                        else ["Use the local interface."], "blockers": []}
            elif phase == "adopt repaired contract":
                self.assertIn("Funding writes opening principal in the release ledger entry.", request)
                self.assertIn("Use the local interface.", request)
                data = {"interface": "local", "plan": "Build", "blockers": []}
            elif phase == "build preview":
                if recovery:
                    self.assertIn("Funding writes opening principal", request)
                builds[feature] += 1
                if feature == "independent":
                    building.set()
                    if answer_while_building:
                        self.assertTrue(finish.wait(5))
                data = {"files": [{"path": f"{feature}.py", "content": "print('ok')"}]}
            else:
                raise AssertionError(stage)
            return json.dumps(data)

        class FixedSuite:
            fixed_product_scope = True
            scope = "Fictional fixed acceptance fixture."
            owners = set()

            def run(self, files, **_):
                return {"verdict": "PASS", "candidate_digest": web.candidate_digest(files), "checks": []}

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "select_suite", return_value=FixedSuite() if fixed_scope else None),
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None),
              patch.object(web, "ask_role", side_effect=ask)):
            client = web.app.test_client()
            response = client.post("/start", json={"goal": brief, "workflow": "feature-crews",
                                                   "autonomous": True})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(building.wait(5), client.get("/state").get_json()["log"])
            if routine:
                state = self.wait(client, lambda s: s["done"], timeout=5)
                self.assertEqual(state["outcome"], "failed" if repair_fails else "completed")
                self.assertEqual(state["artifact_saved"], not repair_fails)
                self.assertEqual(client.get("/decisions").get_json()["questions"], [])
                if repair_fails:
                    self.assertEqual(builds, {"independent": 1})
                    self.assertIn("not an owner decision", "\n".join(state["log"]))
                    stages = {stage["name"]: stage["status"] for stage in state["stages"]}
                    self.assertEqual(stages["blocked: adopt corrected contract"], "failed")
                    self.assertEqual(stages["blocked: build preview"], "deferred")
                    self.assertNotIn("waiting", stages.values())
                    if resume_repair:
                        run_id = state["run_id"]
                        self.assertEqual(client.post("/resume", json={"run_id": run_id}).status_code, 200)
                        resumed = self.wait(client, lambda s: s["done"] and s["resumed"], timeout=5)
                        self.assertEqual(resumed["run_id"], run_id)
                        self.assertEqual(resumed["outcome"], "completed", resumed["log"])
                        self.assertTrue(resumed["artifact_saved"])
                        self.assertEqual(len(repair_calls), 2)
                        self.assertIn("Reused completed reply: Resolve draft gaps before asking owner",
                                      "\n".join(resumed["log"]))
                        self.assertEqual(client.get("/decisions").get_json()["questions"], [])
                else:
                    self.assertEqual(builds, {"independent": 1, "blocked": 1, "dependent": 1})
                return
            try:
                if not answer_while_building:
                    state = self.wait(client, lambda s: s["done"], timeout=5)
                    self.assertEqual(state["outcome"], "waiting")
                    stages = {stage["name"]: stage["status"] for stage in state["stages"]}
                    self.assertEqual(stages["blocked: build preview"], "waiting")
                    self.assertEqual(stages["dependent: build preview"], "waiting")
                    self.assertNotEqual(stages["blocked: adopt shared contract"], "waiting")
                    self.assertFalse(state["artifact_saved"])
                    self.assertEqual(client.get(f"/runs/{state['run_id']}/download").status_code, 404)
                    # Rebuild the process-local view and read the same durable question.
                    web.run_state["io"] = None
                questions = client.get("/decisions").get_json()["questions"]
                self.assertEqual(len(questions), 1)
                q = questions[0]
                self.assertEqual(q["details"]["blocked_features"], ["blocked", "dependent"])
                self.assertIn(product, q["details"]["issues"]["blocked"][0])
                self.assertNotIn(technical, json.dumps(q))
                self.assertEqual(builds, {"independent": 1})
                if legacy:
                    import sqlite3
                    run_id, legacy_id = q["run_id"], q["id"]
                    history = web.project_history
                    url = "/decisions/return-to-crews"
                    self.assertFalse(q["can_return"])
                    self.assertEqual(client.post(url, json={"run_id": run_id}).status_code, 409)
                    saved_details = {"issues": {"blocked": [legacy_gap, product]},
                                     "blocked_features": ["blocked", "dependent"], "triage_version": 2}
                    # Recreate the exact old row shape with no triage version.
                    with sqlite3.connect(history.path) as db:
                        db.execute("UPDATE decision_questions SET details = ? WHERE id = ?",
                                   (json.dumps(saved_details), legacy_id))
                    history.ask_decision(run_id, "e" * 64, {"issues": {"blocked": ["Delete notes?"]},
                                                           "blocked_features": ["blocked"]})
                    self.assertTrue(history.answer_decision(run_id, "e" * 64, existing_answer))
                    self.assertTrue(any(x["can_return"] for x in client.get("/decisions").get_json()["questions"]))
                    # Active service blocks the re-review without retiring anything.
                    active = web.WebIO()
                    web.run_state["io"] = active
                    self.assertEqual(client.post(url, json={"run_id": run_id}).status_code, 409)
                    web.run_state["io"] = None
                    legacy_review = True
                    self.assertEqual(client.post(url, json={"run_id": run_id,
                                                          "answer": "DO NOT STORE"}).status_code, 200)
                    state = self.wait(client, lambda s: s["done"], timeout=5)
                    self.assertEqual(state["run_id"], run_id)
                    self.assertEqual(history.get(run_id)["brief"], brief)
                    self.assertEqual(builds["independent"], 1)
                    rows = {x["id"]: x for x in history.decisions(run_id)}
                    self.assertEqual(rows["e" * 64]["answer"], existing_answer)
                    self.assertIsNone(rows[legacy_id]["answer"])
                    self.assertEqual(rows[legacy_id]["details"], saved_details)
                    if legacy_review_fails:
                        self.assertIsNone(rows[legacy_id]["reviewed_at"])
                        self.assertEqual(state["outcome"], "waiting")
                        return
                    self.assertTrue(rows[legacy_id]["reviewed_at"])
                    if legacy_resolves:
                        self.assertEqual(state["outcome"], "completed", state["log"])
                        self.assertEqual(client.get("/decisions").get_json()["questions"], [])
                        return
                    self.assertEqual(state["outcome"], "waiting")
                    inbox = client.get("/decisions").get_json()["questions"]
                    self.assertEqual(len(inbox), 1)
                    self.assertFalse(inbox[0]["can_return"])
                    self.assertIn(product, json.dumps(inbox))
                    self.assertNotIn(legacy_gap, json.dumps(inbox))
                    self.assertFalse(history.answer_decision(run_id, legacy_id, "stale answer"))
                    return
                result = client.post("/decisions/answer", json={
                    "run_id": q["run_id"], "question_id": q["id"], "answer": note})
                self.assertEqual(result.status_code, 200)
                if answer_while_building:
                    self.assertFalse(result.get_json()["resumed"])
                self.assertEqual(client.post("/decisions/answer", json={
                    "run_id": q["run_id"], "question_id": q["id"], "answer": "Duplicate"}).status_code, 409)
            finally:
                finish.set()
            state = self.wait(client, lambda s: s.get("outcome") == "completed", timeout=5)
            self.assertEqual(state["run_id"], q["run_id"])
            self.assertEqual(builds, {"independent": 1, "blocked": 1, "dependent": 1})
            self.assertTrue(state["artifact_saved"])
            self.assertEqual(client.get("/decisions").get_json()["questions"], [])

    def test_adviser_drafts_without_answering_or_starting_a_run(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "start_run") as start,
              patch.object(web, "ask_role") as ask):
            client = web.app.test_client()
            history = web.project_history
            run_id = history.start("Use fictional data and local storage.", "", workflow="feature-crews")
            history.update(run_id, "waiting")
            qid = "b" * 64
            history.ask_decision(run_id, qid, {"issues": {"storage": ["Cloud or local?"]},
                                 "blocked_features": ["storage"], "prior_note": "Use SQLite."})
            request = {"run_id": run_id, "question_id": qid}
            self.assertEqual(client.post("/decisions/suggest", json={**request, "question_id": "a"*64})
                             .status_code, 409)
            ask.assert_not_called()

            ask.return_value = json.dumps({"classification": "routine",
                                           "reason": "The brief already says local.",
                                           "owner_choice": "",
                                           "directives": ["Use SQLite locally."]})
            response = client.post("/decisions/suggest", json=request)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["advice"]["draft"], "Use SQLite locally.")
            self.assertEqual(response.get_json()["advice"]["owner_choice"], "")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertIn("Decision Adviser", ask.call_args.args[0])
            self.assertIn("Use fictional data and local storage", ask.call_args.args[1])
            self.assertIn("Use SQLite.", ask.call_args.args[1])
            self.assertIn("Cloud or local?", ask.call_args.args[1])
            self.assertIsNone(history.decisions(run_id)[0]["answer"])
            self.assertEqual(history.get(run_id)["status"], "waiting")
            start.assert_not_called()

            ask.return_value = '{"classification":"authority","reason":"Choose","draft":null}'
            self.assertEqual(client.post("/decisions/suggest", json=request).status_code, 503)
            self.assertIsNone(history.decisions(run_id)[0]["answer"])
            history.answer_decision(run_id, qid, "Use SQLite.")
            self.assertEqual(client.post("/decisions/suggest", json=request).status_code, 409)
            self.assertEqual(ask.call_count, 3)
            start.assert_not_called()

    def test_stopping_parked_run_closes_question(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None})):
            client = web.app.test_client()
            run_id = web.project_history.start("Notes", "", workflow="feature-crews")
            web.project_history.update(run_id, "waiting")
            web.project_history.ask_decision(run_id, "a" * 64,
                {"issues": {"blocked": ["Local or remote?"]}, "blocked_features": ["blocked"]})
            self.assertEqual(client.post("/stop", json={"run_id": run_id}).status_code, 200)
            self.assertEqual(client.get("/decisions").get_json()["questions"], [])
            self.assertEqual(client.post("/decisions/answer", json={
                "run_id": run_id, "question_id": "a" * 64, "answer": "Local"}).status_code, 409)

    def test_recovery_creates_a_child_and_reruns_only_qa_and_repairs(self):
        web = _import_webapp()
        before, after = LoanModel(), LoanModel()
        recovering = False
        qa_calls = []

        def approve(client, previous=None):
            gate = self.wait(client, lambda s: s["pending_kind"] == "approval"
                             and s["pending_id"] != previous)
            response = client.post("/answer", json={"run_id": gate["run_id"],
                                   "prompt_id": gate["pending_id"], "value": "y"})
            self.assertEqual(response.status_code, 200, response.get_json())
            return gate["pending_id"]

        class FixtureSuite(web.IntegrationSuite):
            def run(self, files, *, check_stop):
                check_stop()
                qa_calls.append(recovering)
                passed = recovering and any("def submit_application" in f["content"] for f in files)
                return {"verdict": "PASS" if passed else "CHANGES_REQUIRED",
                        "candidate_digest": web.candidate_digest(files), "suite_digest": self.digest,
                        "checks": [{"name": "Fixture lifecycle", "owners": ["cli"],
                                    "status": "PASS" if passed else "FAIL",
                                    "reason": "Submit interface unavailable."}]}

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None),
              patch.object(web, "select_suite", return_value=FixtureSuite(LOAN_CHECKS))):
            client = web.app.test_client()
            with patch.object(web, "ask_role", side_effect=before):
                response = client.post("/start", json={"workflow": "feature-crews", "goal": LOAN_BRIEF,
                    "autonomous": False, "integration_checks": LOAN_CHECKS})
                self.assertEqual(response.status_code, 200, response.get_json())
                first = approve(client)
                approve(client, first)
                failed = self.wait(client, lambda s: s["done"])
            parent = failed["run_id"]
            self.assertEqual(failed["outcome"], "failed")
            original = web.candidate_store().load(parent)
            self.assertEqual(original["evidence"]["verdict"], "CHANGES_REQUIRED")
            listed = client.get("/history").get_json()["projects"][0]
            self.assertTrue(listed["recoverable"])
            self.assertFalse(listed["resumable"])
            self.assertEqual(client.post("/resume", json={"run_id": parent}).status_code, 409)
            self.assertIn("Recover from saved work", client.get("/").get_data(as_text=True))

            recovering = True
            with patch.object(web, "ask_role", side_effect=after):
                response = client.post("/recover", json={"run_id": parent})
                self.assertEqual(response.status_code, 200, response.get_json())
                pending = self.wait(client, lambda s: s["pending_kind"] == "approval")
                self.assertNotEqual(pending["run_id"], parent)
                self.assertIn("feature backlog", pending["pending_prompt"])
                self.assertEqual(after.calls, [])
                stale = client.post("/answer", json={"run_id": parent,
                                    "prompt_id": pending["pending_id"], "value": "y"})
                self.assertEqual(stale.status_code, 409)
                first = approve(client)
                approve(client, first)
                child = self.wait(client, lambda s: s["done"])
            self.assertEqual((child["outcome"], child["verification"]), ("completed", "PASS"))
            self.assertNotEqual(child["run_id"], parent)
            self.assertFalse(child["resumed"])
            self.assertEqual(web.project_history.get(child["run_id"])["parent_id"], parent)
            self.assertEqual(web.project_history.get(parent)["status"], "failed")
            self.assertEqual(web.candidate_store().load(parent), original)
            self.assertEqual(after.calls, ["cli: integration repair", PEER_ANSWER, PEER_RECHECK])
            self.assertEqual(qa_calls, [False, False, True, True])
            self.assertNotIn("[checkpoint] Reused the earlier approval", "\n".join(child["log"]))

    def test_recovery_refuses_a_parent_with_inbox_decisions(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "start_run") as start):
            parent = web.project_history.start("Unchanged brief", "", workflow="feature-crews")
            web.project_history.ask_decision(parent, "a" * 64,
                {"issues": {"blocked": ["Local or remote?"]}, "blocked_features": ["blocked"]})
            web.project_history.update(parent, "failed")
            files = [{"path": "app.py", "content": "fixture"}]
            web.candidate_store().save(parent, files, {"verdict": "NOT_RUN",
                "candidate_digest": web.candidate_digest(files)})
            source = web.run_checkpoint(parent)
            source.complete(source.reserve("build", "a" * 64), {"saved": True})
            response = web.app.test_client().post("/recover", json={"run_id": parent})
            self.assertEqual(response.status_code, 409)
            start.assert_not_called()

    def test_resume_endpoint_validates_and_passes_an_optional_decision(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "start_run", return_value=(True, None)) as start):
            client = web.app.test_client()
            run_id = web.project_history.start("Unchanged brief", "", workflow="feature-crews")
            web.project_history.update(run_id, "failed")
            checkpoint = web.run_checkpoint(run_id)
            checkpoint.complete(checkpoint.reserve("stage", "a" * 64), {"saved": True})
            for invalid in ({}, 1, "x" * 4001, chr(0)):
                self.assertEqual(client.post("/resume", json={
                    "run_id": run_id, "reconciliation_note": invalid}).status_code, 400)
            start.assert_not_called()
            self.assertEqual(client.post("/resume", json={
                "run_id": run_id, "reconciliation_note": "  Store receipts locally.  "}).status_code, 200)
            self.assertEqual(start.call_args.args, ("Unchanged brief",))
            self.assertEqual(start.call_args.kwargs["reconciliation_note"], "Store receipts locally.")
            self.assertEqual(start.call_args.kwargs["resume_id"], run_id)
            html = client.get("/").get_data(as_text=True)
            self.assertIn("Resume with decision", html)
            self.assertIn("JSON.stringify({run_id: project.id, reconciliation_note: reconciliationNote})", html)

    def test_resume_is_validated_before_any_model_call(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None),
              patch.object(web, "ask_role", side_effect=AssertionError("no model call"))):
            history, client = web.project_history, web.app.test_client()

            def row(status, workflow="feature-crews", saved=True):
                run_id = history.start("brief", "", workflow=workflow,
                                       example="loan-crew-pilot" if workflow == "feature-crews" else None)
                history.update(run_id, status)
                if saved:
                    checkpoint = web.run_checkpoint(run_id)
                    checkpoint.complete(checkpoint.reserve("Product backlog", "a" * 64), {"epics": []})
                return run_id

            def resume(run_id):
                return client.post("/resume", json={"run_id": run_id})

            for bad in (None, "../x", "not-a-uuid", 7):
                self.assertEqual(resume(bad).status_code, 400)
            self.assertEqual(resume(str(uuid4())).status_code, 404)
            for final in ("completed", "stopped", "rejected"):
                with self.subTest(final=final):
                    self.assertEqual(resume(row(final)).status_code, 409)
            self.assertEqual(resume(row("running", workflow="release")).status_code, 409)
            self.assertEqual(resume(row("running", saved=False)).status_code, 409)
            self.assertEqual(resume(row("failed", saved=False)).status_code, 409)
            spent = row("failed")
            checkpoint = web.run_checkpoint(spent)
            checkpoint.limit = 1
            with patch.object(web, "run_checkpoint", return_value=checkpoint):
                self.assertEqual(resume(spent).status_code, 409)
                listed = {p["id"]: p for p in client.get("/history").get_json()["projects"]}
                self.assertFalse(listed[spent]["resumable"])

            corrupt = row("running")
            with sqlite3.connect(Path(tmp) / "run_checkpoints.sqlite3") as db:
                db.execute("UPDATE crew_calls SET result = '{}' WHERE run_id = ?", (corrupt.replace("-", ""),))
            reply = resume(corrupt)
            self.assertEqual(reply.status_code, 422)
            self.assertIn("integrity", reply.get_json()["error"])
            self.assertEqual(history.get(corrupt)["status"], "running")  # the refusal changed nothing

            busy = row("running")
            lease = RunLease(Path(tmp) / "run_locks", busy)  # as if another server process held it
            self.assertTrue(lease.acquire())
            try:
                listed = {p["id"]: p for p in client.get("/history").get_json()["projects"]}
                self.assertFalse(listed[busy]["resumable"])
                self.assertEqual(resume(busy).status_code, 409)
            finally:
                lease.release()
            listed = {p["id"]: p for p in client.get("/history").get_json()["projects"]}
            self.assertTrue(listed[busy]["resumable"])

    @skipIf(runtime_problem(), "offline QA sandbox unavailable")
    def test_custom_suite_resumes_mid_repair_under_same_run_id(self):
        web = _import_webapp()
        reached, release = Event(), Event()

        def hold(stage):
            if stage == PEER_ANSWER:
                reached.set()
                release.wait(30)
                raise SystemExit("[test] the first process is gone")

        before = LoanModel(hold=hold)
        with (tempfile.TemporaryDirectory() as first_dir, tempfile.TemporaryDirectory() as second_dir,
              patch.object(web, "project_history", ProjectHistory(Path(first_dir) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None),
              patch.object(web, "ask_role", side_effect=before)):
            client = web.app.test_client()
            self.assertEqual(client.post("/start", json={
                "workflow": "feature-crews", "goal": LOAN_BRIEF, "autonomous": True,
                "integration_checks": LOAN_CHECKS}).status_code, 200)
            self.assertTrue(reached.wait(60), "the repair request was never sent to its owner")
            first_io = web.run_state["io"]
            run_id = first_io.run_id
            self.assertEqual(web.project_history.get(run_id)["integration_checks"], LOAN_CHECKS)
            # Another server on the same data cannot resume while this process holds the run.
            with patch.object(web, "run_state", {"io": None}):
                self.assertEqual(client.post("/resume", json={"run_id": run_id}).status_code, 409)
            # A restarted process sees exactly what was committed: copy history and checkpoint.
            for name in ("history.db", "run_checkpoints.sqlite3"):
                shutil.copy2(Path(first_dir) / name, Path(second_dir) / name)

            after = LoanModel()
            with (patch.object(web, "project_history", ProjectHistory(Path(second_dir) / "history.db")),
                  patch.object(web, "run_state", {"io": None}),
                  patch.object(web, "ask_role", side_effect=after)):
                listed = client.get("/history").get_json()["projects"]
                self.assertEqual([(p["id"], p["status"], p["resumable"]) for p in listed],
                                 [(run_id, "interrupted", True)])
                self.assertEqual(client.post("/resume", json={"run_id": run_id}).status_code, 200)
                self.assertEqual(client.post("/resume", json={"run_id": run_id}).status_code, 409)
                state = self.wait(client, lambda s: s["done"])
                self.assertEqual((state["run_id"], state["resumed"], state["outcome"], state["verification"]),
                                 (run_id, True, "completed", "PASS"))
                self.assertEqual(after.calls, [PEER_ANSWER, PEER_RECHECK])
                log = "\n".join(state["log"])
                self.assertIn("[checkpoint] Reused completed reply: cli: integration repair", log)
                self.assertIn("[checkpoint] Reused the earlier approval", log)
                board = {item["id"]: item for item in state["workboard"]}
                request = board["repair:cli:1"]
                self.assertEqual((request["requester"], request["owner"]), ("cli", "submit"))
                self.assertEqual([s["status"] for s in request["lifecycle"]], ["open", "revised", "verified"])
                self.assertTrue(all(item["status"] == "verified" for key, item in board.items()
                                    if key.startswith("qa:")))
                self.assertIn("resumeProject", client.get("/").get_data(as_text=True))
                with patch.object(web, "run_state", {"io": None}):  # served from retained history
                    projects = client.get("/history").get_json()["projects"]
                    self.assertEqual([(p["id"], p["status"]) for p in projects], [(run_id, "completed")])
                    download = client.get(projects[0]["download_url"])
                    self.assertIn("-verified.zip", download.headers["Content-Disposition"])
                    self.assertEqual(download_summary(download.data), ("PASS", "PASS", True))
                    with ZipFile(BytesIO(download.data)) as archive:
                        evidence = json.loads(archive.read("verification.json"))
                        self.assertEqual(evidence["suite_digest"], web.IntegrationSuite(LOAN_CHECKS).digest)
                    self.assertEqual(client.post("/resume", json={"run_id": run_id}).status_code, 409)
            release.set()  # end the first worker inside its own data folder
            deadline = time.monotonic() + 30
            while not first_io.done and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(first_io.done)

    @skipIf(runtime_problem(), "offline QA sandbox unavailable")
    def test_resume_failed_run_reuses_valid_legacy_replies_but_redoes_invalid_one(self):
        web = _import_webapp()
        original_digest = feature_crews._digest
        model = LoanModel()

        def legacy_digest(value):
            if isinstance(value, tuple) and value[0] in {
                    "peer-answer-coverage-v1", "repair-owned-files-v1", "repair-owned-answers-v1"}:
                return original_digest(value[1])
            return original_digest(value)

        def bad_reply(system, task, *, stage, **kwargs):
            if stage == PEER_RECHECK:
                raise SystemExit("The previous runner failed following an incomplete owner reply.")
            raw = model(system, task, stage=stage, **kwargs)
            if stage == PEER_ANSWER:
                return json.dumps({**json.loads(raw), "answers": []})
            return raw

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None)):
            client = web.app.test_client()
            with (patch.object(web, "ask_role", side_effect=bad_reply),
                  patch.object(feature_crews, "_digest", side_effect=legacy_digest),
                  patch.object(feature_crews, "_check_answer_ids")):
                self.assertEqual(client.post("/start", json=LOAN).status_code, 200)
                failed = self.wait(client, lambda s: s["done"])
            run_id = failed["run_id"]
            self.assertEqual(failed["outcome"], "failed")
            projects = client.get("/history").get_json()["projects"]
            self.assertEqual([(p["id"], p["status"], p["resumable"]) for p in projects],
                             [(run_id, "failed", True)])
            after = LoanModel()
            with patch.object(web, "ask_role", side_effect=after):
                self.assertEqual(client.post("/resume", json={"run_id": run_id}).status_code, 200)
                complete = self.wait(client, lambda s: s["done"])
            self.assertEqual((complete["run_id"], complete["outcome"], complete["verification"]),
                             (run_id, "completed", "PASS"))
            self.assertEqual(after.calls, [PEER_ANSWER, PEER_RECHECK])
            self.assertIn(f"[checkpoint] Redoing a saved reply that failed validation: {PEER_ANSWER}",
                          complete["log"])
            self.assertEqual(len(web.project_history.recent()), 1)
            response = client.get(complete["download_url"])
            self.assertEqual(download_summary(response.data), ("PASS", "PASS", True))

    def test_stop_is_final_and_never_resumable(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None),
              patch.object(web, "ask_role", side_effect=LoanModel())):
            client = web.app.test_client()
            self.assertEqual(client.post("/start", json={**LOAN, "autonomous": False}).status_code, 200)
            state = self.wait(client, lambda s: s["pending_prompt"] is not None)
            self.assertEqual(client.post("/stop", json={"run_id": state["run_id"]}).status_code, 200)
            self.assertEqual(web.project_history.get(state["run_id"])["status"], "stopped")
            self.assertEqual(self.wait(client, lambda s: s["done"])["outcome"], "stopped")
            with patch.object(web, "run_state", {"io": None}):
                project = client.get("/history").get_json()["projects"][0]
                self.assertEqual((project["status"], project["resumable"]), ("stopped", False))
                self.assertEqual(client.post("/resume", json={"run_id": state["run_id"]}).status_code, 409)
            # The unanswered backlog prompt was never recorded as an approval.
            with sqlite3.connect(Path(tmp) / "run_checkpoints.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM crew_approvals").fetchone()[0], 0)


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
@skipIf(runtime_problem(), "offline QA sandbox unavailable")
class RealProcessRestartTests(TestCase):
    """Kill -9 the real web app process mid-repair, start a new one, and resume."""

    def serve(self, data, *flags):
        port = _free_port()
        log_path = data / f"server-{port}.log"
        log = log_path.open("w")
        process = subprocess.Popen([sys.executable, str(ROOT / "tests" / "loan_restart_server.py"),
                                    str(data), str(port), *flags], cwd=ROOT, stdout=log, stderr=log)
        self.addCleanup(log.close)
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                urlopen(base + "/", timeout=2).read()
                return process, base
            except OSError:
                time.sleep(.1)
        self.fail("test server did not start: " + log_path.read_text())

    def call(self, url, body=None):
        request = Request(url, data=None if body is None else json.dumps(body).encode(),
                          headers={"Content-Type": "application/json"},
                          method="GET" if body is None else "POST")
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, response.read(), response.headers
        except HTTPError as error:
            return error.code, error.read(), error.headers

    def until_done(self, base, timeout=120):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = json.loads(self.call(base + "/state")[1])
            if state["done"]:
                return state
            time.sleep(.2)
        self.fail("resumed run did not finish")

    def test_killed_server_resumes_the_same_run_without_repeating_completed_calls(self):
        self.assert_restart("--crash-at-peer-answer", [PEER_ANSWER, PEER_RECHECK])

    def test_committed_request_wakes_its_owner_after_restart(self):
        self.assert_restart("--crash-after-request", [PEER_ANSWER, PEER_RECHECK])

    def test_saved_owner_revision_is_acknowledged_without_a_second_model_call(self):
        self.assert_restart("--crash-after-revision", [PEER_RECHECK])

    def assert_restart(self, mode, remaining_calls):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            first, base = self.serve(data, mode)
            self.assertEqual(self.call(base + "/start", LOAN)[0], 200)
            deadline = time.monotonic() + 120
            while not (data / "crash-boundary").exists() and time.monotonic() < deadline:
                time.sleep(.1)
            self.assertTrue((data / "crash-boundary").exists(), f"never reached the crash boundary: {mode}")
            run_id = json.loads(self.call(base + "/state")[1])["run_id"]
            first.kill()  # SIGKILL: no finally block, no status update; the OS drops the lease
            first.wait()

            _, base = self.serve(data)
            projects = json.loads(self.call(base + "/history")[1])["projects"]
            self.assertEqual([(p["id"], p["status"], p["resumable"]) for p in projects],
                             [(run_id, "interrupted", True)])
            self.assertEqual(self.call(base + "/resume", {"run_id": run_id})[0], 200)
            self.assertEqual(self.call(base + "/resume", {"run_id": run_id})[0], 409)
            state = self.until_done(base)
            self.assertEqual((state["run_id"], state["resumed"], state["outcome"], state["verification"]),
                             (run_id, True, "completed", "PASS"))

            before = (data / "calls-before-restart.log").read_text().splitlines()
            after = (data / "calls-after-restart.log").read_text().splitlines()
            self.assertEqual(after, remaining_calls)
            self.assertEqual(sum(stage.endswith("integration repair") for stage in before), 4)
            self.assertEqual(before.count(PEER_ANSWER), int(mode != "--crash-after-request"))
            request = next(item for item in state["workboard"] if item["id"] == "repair:cli:1")
            self.assertEqual([event["status"] for event in request["lifecycle"]],
                             ["open", "revised", "verified"])
            status, body, headers = self.call(base + f"/runs/{run_id}/download")
            self.assertEqual(status, 200)
            self.assertIn("-verified.zip", headers["Content-Disposition"])
            self.assertEqual(download_summary(body), ("PASS", "PASS", True))
            self.assertEqual(len(json.loads(self.call(base + "/history")[1])["projects"]), 1)
            self.assertEqual(self.call(base + "/resume", {"run_id": run_id})[0], 409)
