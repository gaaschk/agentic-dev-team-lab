import importlib.util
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
