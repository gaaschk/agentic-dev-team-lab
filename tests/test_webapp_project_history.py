import html
import importlib.util
import re
from uuid import uuid4
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from team_agents.agent_retry import AgentRetry
from team_agents.project_history import ProjectHistory
from test_webapp import _import_webapp
from workflows.runner import Approval, Step


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class ProjectHistoryWebTests(TestCase):
    def test_project_brief_preserves_original_text_for_current_and_saved_runs(self):
        web = _import_webapp()
        brief = "\nFirst line\n\n  preserve indentation <script>literal()</script> & text\n"
        with tempfile.TemporaryDirectory() as tmp:
            history = ProjectHistory(Path(tmp) / "history.db")
            past = history.start(brief, "")
            history.update(past, "completed")
            current = SimpleNamespace(run_id=str(uuid4()), goal="A different brief.\n" + brief)
            with (patch.object(web, "project_history", history),
                  patch.object(web, "run_state", {"io": current})):
                client = web.app.test_client()
                for run_id, original in ((past, brief), (current.run_id, current.goal)):
                    response = client.get(f"/runs/{run_id}/brief")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    markup = response.get_data(as_text=True)
                    self.assertNotIn("<script>", markup)
                    self.assertEqual(html.unescape(re.search(
                        r'<div class="project-brief-text">(.*?)</div>', markup, re.S).group(1)), original)
                self.assertEqual(client.get(f"/runs/{uuid4()}/brief").status_code, 404)
                self.assertEqual(client.post(f"/runs/{past}/brief").status_code, 405)
                self.assertEqual(history.get(past)["status"], "completed")

    def test_handoffs_remain_visible_after_restart_and_replay_is_idempotent(self):
        web = _import_webapp()
        with tempfile.TemporaryDirectory() as tmp:
            history = ProjectHistory(Path(tmp) / "history.db")
            run_id = history.start("Loan demo", "", workflow="feature-crews")
            other = history.start("Other demo", "", workflow="feature-crews")
            history.update(run_id, "running")
            first = web.WebIO()
            with patch.object(web, "project_history", history):
                checkpoint = web.run_checkpoint(run_id)
                first.restore_handoffs(checkpoint)
                item = {"id": "funding:servicing", "kind": "request", "requester": "servicing",
                        "owner": "funding", "requirement_id": "opening-principal",
                        "text": "<script>literal</script>", "status": "open",
                        "revision": "design r1", "input_digest": "original-design"}
                first.post_board(item)
                revised = dict(item, status="revised", revision="design r2", input_digest="new-design")
                first.post_board(revised)
                with patch.object(web, "run_state", {"io": None}):
                    client = web.app.test_client()
                    url = f"/runs/{run_id}/handoffs"
                    saved = client.get(url)
                    self.assertEqual(saved.status_code, 200)
                    self.assertEqual(saved.headers["Cache-Control"], "no-store")
                    self.assertIn(b"open \xe2\x86\x92 revised", saved.data)
                    self.assertNotIn(b"<script>", saved.data)
                    self.assertIn(b"&lt;script&gt;literal&lt;/script&gt;", saved.data)
                    self.assertIn(b"No durable crew handoffs", client.get(f"/runs/{other}/handoffs").data)
                    self.assertEqual(client.get(f"/runs/{uuid4()}/handoffs").status_code, 404)
                    self.assertEqual(client.post(url).status_code, 405)

                resumed = web.WebIO()
                resumed.restore_handoffs(web.run_checkpoint(run_id))
                resumed.post_board(item)
                resumed.post_board(revised)
                self.assertEqual(resumed.workboard, first.workboard)
                resumed.post_board(dict(revised, status="verified"))
                resumed.post_board(dict(item, input_digest="different-design"))
                with patch.object(web, "run_state", {"io": resumed}):
                    board = web.app.test_client().get("/state").get_json()["workboard"]
                    self.assertEqual([step["status"] for step in board[0]["lifecycle"]],
                                     ["open", "revised", "verified", "open"])
                    self.assertNotIn("input_digest", board[0])

    def test_saved_templates_are_reusable_without_leaking_authority_or_starting_runs(self):
        web = _import_webapp()
        with tempfile.TemporaryDirectory() as tmp:
            history = ProjectHistory(Path(tmp) / "history.db")
            run_id = history.start("Keep my original brief.", "", autonomous=True, workflow="feature-crews",
                                   repo_snapshot={"private_test_data": "do not copy"})
            history.update(run_id, "completed")
            with (patch.object(web, "project_history", history),
                  patch.object(web, "run_state", {"io": None}),
                  patch.object(web, "start_run") as launch):
                client = web.app.test_client()
                self.assertEqual(client.get("/templates").get_json()["templates"], [])
                saved = client.post("/templates", json={"run_id": run_id, "name": "Reference workflow"})
                self.assertEqual(saved.status_code, 201)
                key = saved.get_json()["id"]
                self.assertEqual(client.get("/templates").get_json()["templates"],
                                 [{"id": key, "name": "Reference workflow"}])
                template = client.get("/templates/" + key)
                self.assertEqual(template.headers["Cache-Control"], "no-store")
                self.assertEqual(template.get_json(),
                                 {"name": "Reference workflow", "brief": "Keep my original brief.",
                                  "example": None, "integration_checks": None})
                self.assertEqual(client.post("/templates", json={"run_id": run_id,
                                                                 "name": "reference workflow"}).status_code, 400)
                self.assertEqual(client.get(f"/templates/{uuid4()}").status_code, 404)
                self.assertEqual(history.get(run_id)["status"], "completed")
                launch.assert_not_called()

    def test_start_revises_then_retry_creates_a_separate_run(self):
        web = _import_webapp()
        brief = "Keep this original request."
        trace = []
        preview = {"files": [{"path": "old.py", "content": "old"}]}
        final = {"files": [{"path": "final.py", "content": "new"}]}

        def implement(_, *feedback):
            trace.append("implement")
            return final if feedback else preview

        def review(_, proposal):
            trace.append("review")
            return {"verdict": "PASS" if proposal == final else "CHANGES_REQUIRED"}

        class Release:
            def __init__(self, **_):
                pass

            def planning(self):
                def plan(_, goal):
                    trace.append(goal)
                    return {"goal": goal}
                return (Step("Plan", ("goal",), "team_plan", plan),
                        Approval("team_plan", "approved_team", "Approve this team?", "Rejected"))

            def preview(self, data):
                return data

            def approved_nodes(self, _):
                return (Step("Implement", (), "proposal", implement, job="implement"),
                        Step("Review", ("proposal",), "review", review, kind="check", job="review"))

        def wait(client):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                state = client.get("/state").get_json()
                if state["done"]:
                    return state
                time.sleep(0.01)
            self.fail("Worker did not finish")

        with tempfile.TemporaryDirectory() as tmp:
            history = ProjectHistory(Path(tmp) / "history.db")
            team = SimpleNamespace(checked=set(), notes={})
            ops = SimpleNamespace(exhausted=lambda: False, stage_failures=0)
            with (patch.object(web, "project_history", history),
                  patch.object(web, "run_state", {"io": None}),
                  patch.object(web, "operations_preflight", return_value=None),
                  patch.object(web, "list_routes", return_value=[]),
                  patch.object(web, "build_runtime", return_value=(ops, team, AgentRetry())),
                  patch.object(web, "ManagedRelease", Release)):
                client = web.app.test_client()
                self.assertEqual(client.post("/start", json={"goal": brief, "autonomous": True,
                                                              "output_dir": tmp}).status_code, 200)
                first = wait(client)
                self.assertEqual(first["outcome"], "completed")
                self.assertEqual(first["verification"], "NOT_RUN")
                self.assertTrue(first["artifact_saved"])
                self.assertEqual(client.get(first["download_url"]).status_code, 200)
                old = client.get("/history").get_json()["projects"][0]
                old_output = Path(old["run_path"])
                self.assertEqual((old_output / "draft" / "old.py").read_text(), "old")
                self.assertFalse((old_output / "workspace" / "proposal" / "old.py").exists())
                self.assertEqual(list((old_output / "implementation").iterdir()),
                                 [old_output / "implementation" / "final.py"])
                self.assertEqual(client.post("/retry", json={"run_id": old["id"]}).status_code, 200)
                self.assertEqual(wait(client)["outcome"], "completed")
                new, retained = client.get("/history").get_json()["projects"]
                self.assertEqual(retained, old)
                self.assertEqual(new["parent_id"], old["id"])
                self.assertEqual(new["brief"], brief)
                self.assertNotEqual(new["run_path"], old["run_path"])
                self.assertEqual(trace, [brief, "implement", "review", "implement", "review"] * 2)

    def test_a_recorded_run_from_a_previous_server_is_interrupted(self):
        web = _import_webapp()
        with tempfile.TemporaryDirectory() as tmp:
            history = ProjectHistory(Path(tmp) / "history.db")
            run_id = history.start("Old brief", "")
            history.update(run_id, "running")
            with patch.object(web, "project_history", history), patch.object(web, "run_state", {"io": None}):
                client = web.app.test_client()
                self.assertEqual(client.get("/history").get_json()["projects"][0]["status"], "interrupted")
                self.assertEqual(client.post("/retry", json={"run_id": "missing"}).status_code, 404)

    def test_release_without_output_directory_survives_restart_with_exact_qa_evidence(self):
        web = _import_webapp()
        files = [{"path": "main.py", "content": "print('ready')"}]
        evidence = {"verdict": "PASS", "candidate_digest": web.candidate_digest(files),
                    "checks": [{"criterion_id": "AC1", "name": "prints ready", "status": "PASS"}]}

        class Release:
            def __init__(self, **_):
                pass
            def planning(self):
                return (Step("Plan", ("goal",), "approved_team", lambda _f, _g: {}),)
            def preview(self, result):
                return result
            def approved_nodes(self, _):
                return ()

        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "history.db")),
              patch.object(web, "run_state", {"io": None}),
              patch.object(web, "operations_preflight", return_value=None),
              patch.object(web, "list_routes", return_value=[]),
              patch.object(web, "build_runtime", return_value=(None, SimpleNamespace(notes={}), AgentRetry())),
              patch.object(web, "ManagedRelease", Release),
              patch.object(web, "run_delivery", return_value={"proposal": {"files": files}, "qa_verify": evidence})):
            client = web.app.test_client()
            self.assertEqual(client.post("/start", json={"goal": "Print ready", "autonomous": True}).status_code, 200)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                state = client.get("/state").get_json()
                if state["done"]:
                    break
                time.sleep(.01)
            self.assertEqual(state["outcome"], "completed")
            self.assertEqual(state["verification"], "PASS")
            self.assertIsNone(state["output_dir"])
            with patch.object(web, "run_state", {"io": None}):
                self.assertEqual(client.get(state["download_url"]).status_code, 200)
                history = client.get("/history").get_json()["projects"][0]
                self.assertEqual(history["verification"], "PASS")
                self.assertEqual(history["download_url"], state["download_url"])
            page = client.get("/").get_data(as_text=True)
            self.assertIn("Workflow finished. Acceptance checks not run; download is a draft.", page)
            self.assertIn("Verification scope: ", page)
            self.assertIn("start a new run with these settings", page)
