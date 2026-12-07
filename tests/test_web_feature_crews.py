import importlib.util
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from team_agents.project_history import ProjectHistory
from test_webapp import _import_webapp


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class WebFeatureCrewTests(TestCase):
    def wait(self, client, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = client.get("/state").get_json()
            if predicate(state):
                return state
            time.sleep(.01)
        self.fail(f"Run did not reach expected state: {state}")

    def test_custom_brief_shows_parallel_workers_and_crew_messages_then_keeps_mode_on_retry(self):
        web = _import_webapp()
        ids = ("storage", "usage")
        parallel = Barrier(2)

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
                            "requests": [], "answers": [
                                {"finding_id": "followup:1:usage:1", "answer": "Use lookup(id)"}]}
                elif phase == "recheck crew requests 1":
                    data = {"requests": []}
                elif phase == "build preview":
                    parallel.wait(timeout=4)
                    data = {"files": [{"path": f"{feature}.py", "content": "pass"}]}
                else:
                    raise AssertionError(stage)
            return json.dumps(data)

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None) as preflight,
              patch.object(web, "ask_role", side_effect=ask),
              patch.object(web, "ManagedRelease") as sequential):
            client = web.app.test_client()
            page = client.get("/").get_data(as_text=True)
            self.assertIn('value="feature-crews"', page)
            self.assertIn('value="loan-crew-pilot"', page)
            reply = client.post("/start", json={"goal": "Build notes", "workflow": "feature-crews",
                                               "autonomous": True})
            self.assertEqual(reply.status_code, 200)
            preflight.assert_called_once_with(verify=False)
            state = self.wait(client, lambda s: s["done"])
            self.assertEqual((state["workflow"], state["outcome"], state["verification"]),
                             ("feature-crews", "completed", "NOT_RUN"))
            stages = {s["name"]: s for s in state["stages"]}
            self.assertIn("storage", stages["Feature dependencies and build waves"]["output"])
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
            self.assertEqual((row["workflow"], row["example"]), ("release", None))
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
