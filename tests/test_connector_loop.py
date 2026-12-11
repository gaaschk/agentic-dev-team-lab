"""Signed connector rehearsal against real local run storage and a disposable Git repo."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID

from team_agents.project_history import ProjectHistory
from team_agents.slack_decisions import SlackDecisions, slack_config
from team_agents.stage_repo_branch import stage_local_branch
import test_github_tasks as github
import test_slack_decisions as slack
import test_stage_repo_branch as git
from test_webapp import _import_webapp


@contextmanager
def loopback_ingress(app):
    from werkzeug.serving import make_server
    from scripts.serve import connector_listener

    servers = []

    def ephemeral(host, _port, app, **options):
        server = make_server(host, 0, app, **options)
        servers.append(server)
        return server

    with connector_listener("127.0.0.1", 5001, app, ephemeral):
        yield f"http://127.0.0.1:{servers[0].server_port}"


def ingress_request(address, route, *, data=None, headers=None):
    request = Request(address + route, data=data, headers=headers or {})
    try:
        with urlopen(request, timeout=3) as response:
            return response.status, response.read()
    except HTTPError as exc:
        with exc:
            return exc.code, exc.read()


@unittest.skipUnless(git.GIT and importlib.util.find_spec("flask"), "Git and Flask required")
class ConnectorLoopTests(unittest.TestCase):
    def test_activity_catalog_only_displays_configuration_booleans(self):
        web = _import_webapp()
        client = web.app.test_client()
        with patch.dict(os.environ, {}, clear=True):
            html = client.get("/").get_data(as_text=True)
            self.assertIn("GitHub issue intake <strong>Off</strong>", html)
            self.assertIn("Slack decision replies <strong>Off</strong>", html)
        with (patch.dict(os.environ, {**github.CONFIG, **slack.ENV}, clear=True),
              patch.object(web, "slack_decisions") as slack_bridge,
              patch.object(web, "github_task_queue") as github_queue):
            html = client.get("/").get_data(as_text=True)
            self.assertIn("GitHub issue intake <strong>Configured</strong>", html)
            self.assertIn("Slack decision replies <strong>Configured</strong>", html)
            self.assertIn("not that delivery was verified", html)
            for value in (github.SECRET, github.CONFIG["LAB_GITHUB_TASK_REPOSITORY"], *slack.ENV.values()):
                self.assertNotIn(value, html)
            slack_bridge.assert_not_called()
            github_queue.assert_not_called()

    def test_actual_loopback_webhook_listener_keeps_operator_routes_private(self):
        web = _import_webapp()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {**github.CONFIG, **slack.ENV}, clear=True):
            history = ProjectHistory(Path(tmp) / "history.sqlite3")
            with patch.object(web, "project_history", history), loopback_ingress(web.app) as address:
                for path in ("/", "/state", "/history", "/decisions", github.TASKS):
                    self.assertEqual(ingress_request(address, path)[0], 404)
                    self.assertEqual(ingress_request(address, path, data=b"{}")[0], 404)
                self.assertEqual(ingress_request(address, github.WEBHOOK)[0], 404)
                self.assertEqual(ingress_request(address, github.WEBHOOK + "?x=1", data=b"{}")[0], 404)
                self.assertEqual(ingress_request(address, github.WEBHOOK, data=b"{}")[0], 401)
                self.assertEqual(ingress_request(address, slack.CALLBACK, data=b"bad")[0], 401)
                for expected in (True, False):
                    body, headers = github.signed(github.event())
                    status, response = ingress_request(address, github.WEBHOOK, data=body, headers=headers)
                    self.assertEqual(status, 202)
                    self.assertEqual(json.loads(response), {"queued": expected})
                self.assertEqual(len(web.app.test_client().get(github.TASKS).get_json()["tasks"]), 1)

    def test_issue_question_reply_and_isolated_branch_share_one_run_after_restart(self):
        self.rehearse_connector_loop()

    def test_early_slack_reply_resumes_when_unrelated_work_reaches_checkpoint(self):
        self.rehearse_connector_loop(early_reply=True)

    def rehearse_connector_loop(self, *, early_reply=False):
        web = _import_webapp()
        crew_ready_to_park = Event()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, base = git.StageBranchTests().fixture(root)
            config = {**github.CONFIG, **slack.ENV}
            history = ProjectHistory(root / "history.sqlite3")
            slack_settings = slack_config(config)
            api = Mock(side_effect=[{"team_id": slack_settings.team}, {"channel": {"id": slack.DM}}, {"ok": True}])
            bridge = SlackDecisions(root / "slack_decisions.sqlite3", slack_settings, api=api)
            snapshot = {"repository": "gaaschk/project", "commit": base,
                        "files": [{"path": "note.txt", "content": "before\n"}]}
            brief = "Update the greeting in note.txt. Confirm which language to use."
            answer = "Use both English and Spanish."
            digest = "a" * 64
            files = [{"path": "note.txt", "content": "Hello / Hola\n"}]
            phases = []

            def wait_for(condition):
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if value := condition():
                        return value
                    time.sleep(.01)
                self.fail("The isolated connector transition did not finish.")

            def finish_crew_turn(goal, *, checkpoint, reconciliation_note, ask_operator, repo_snapshot, **_):
                self.assertEqual(goal, brief)
                self.assertEqual(repo_snapshot["issue_number"], 42)
                self.assertEqual(repo_snapshot["commit"], base)
                phases.append(str(UUID(checkpoint.run_id)))
                if not reconciliation_note:
                    reservation = checkpoint.reserve("prepare", digest)
                    checkpoint.complete(reservation, {"note": "prepared"})
                    ask_operator({"greeting": ["Which language should the greeting use?"]}, ["greeting"])
                    if early_reply:
                        if not crew_ready_to_park.wait(8):
                            raise RuntimeError("The test did not release unrelated crew work.")
                        side_task = checkpoint.reserve("unaffected-work", "b" * 64)
                        checkpoint.complete(side_task, {"note": "finished"})
                    raise web.WaitingForDecision()
                self.assertEqual(reconciliation_note, answer)
                self.assertEqual(checkpoint.completed("prepare", digest), {"note": "prepared"})
                if early_reply:
                    self.assertEqual(checkpoint.completed("unaffected-work", "b" * 64), {"note": "finished"})
                return {"verification": "NOT_RUN", "implementation_preview": {"files": files},
                        "integration_evidence": []}

            def fixture_fetch(repo, env, url, commit):
                self.assertEqual(url, "https://github.com/gaaschk/project")
                self.assertEqual(commit, base)
                subprocess.run([git.GIT, "-C", str(repo), "-c", "protocol.file.allow=always",
                                "fetch", "--no-tags", str(source), commit], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

            with (patch.dict(os.environ, config, clear=True),
                  patch.object(web, "project_history", history),
                  patch.object(web, "run_state", {"io": None}),
                  patch.object(web, "operations_preflight", return_value=None),
                  patch.object(web, "load_public_snapshot", return_value=snapshot),
                  patch.object(web, "run_feature_crews", side_effect=finish_crew_turn),
                  patch.object(web, "slack_decisions", return_value=bridge) as get_bridge,
                  patch("team_agents.stage_repo_branch._fetch", side_effect=fixture_fetch)):
                client = web.app.test_client()
                with loopback_ingress(web.app) as address:
                    body, headers = github.signed(github.event())
                    status, response = ingress_request(address, github.WEBHOOK, data=body, headers=headers)
                    self.assertEqual((status, json.loads(response)), (202, {"queued": True}))
                self.assertEqual(len(client.get(github.TASKS).get_json()["tasks"]), 1)
                self.assertEqual(client.post("/start", json={"goal": brief, "workflow": "feature-crews",
                    "repo": {"url": "https://github.com/gaaschk/project", "commit": base,
                             "paths": ["note.txt"], "issue_number": 42}}).status_code, 200)
                message = wait_for(lambda: api.call_args.args[2] if api.call_count == 3 else None)
                self.assertEqual(message["channel"], slack.DM)
                reference = message["text"].split("/crew-answer ")[1].split()[0]
                run_id, _ = wait_for(lambda: bridge.resolve(reference, slack.DM))
                if early_reply:
                    self.assertEqual(history.get(run_id)["status"], "running")
                else:
                    wait_for(lambda: (data if (data := client.get("/state").get_json()).get("done")
                                      and data["outcome"] == "waiting" else None))
                    # Reopen durable state before the Slack reply as a fresh server would.
                    web.run_state.clear()
                    web.run_state["io"] = None
                    history = web.project_history = ProjectHistory(root / "history.sqlite3")
                    get_bridge.return_value = SlackDecisions(root / "slack_decisions.sqlite3", slack_settings, api=api)
                with loopback_ingress(web.app) as address:
                    status, response = ingress_request(address, github.WEBHOOK, data=body, headers=headers)
                    self.assertEqual((status, json.loads(response)), (202, {"queued": False}))
                    wrong, bad_headers = slack.signed(slack_settings, reference, user="UOTHER000", answer=answer)
                    self.assertEqual(ingress_request(address, slack.CALLBACK, data=wrong, headers=bad_headers)[0], 401)
                    self.assertIsNone(history.decisions(run_id)[0]["answer"])
                    body, headers = slack.signed(slack_settings, reference, answer=answer)
                    status, response = ingress_request(address, slack.CALLBACK, data=body, headers=headers)
                    self.assertEqual(status, 200)
                    self.assertIn("Decision saved", json.loads(response)["text"])
                    self.assertIn("select Continue", json.loads(response)["text"])
                    if early_reply:
                        self.assertEqual(history.get(run_id)["status"], "running")
                        self.assertEqual(history.decisions(run_id)[0]["answer"], answer)
                        self.assertEqual(phases, [run_id])
                        crew_ready_to_park.set()
                    status, response = ingress_request(address, slack.CALLBACK, data=body, headers=headers)
                    self.assertIn("closed or unavailable", json.loads(response)["text"])
                wait_for(lambda: (client.get("/state").get_json().get("outcome") == "completed"
                                  and history.get(run_id)["status"] == "completed"))
                self.assertEqual(phases, [run_id, run_id])
                self.assertEqual(history.decisions(run_id)[0]["answer"], answer)
                self.assertIn(b"+Hello / Hola", client.get(f"/runs/{run_id}/patch").data)
                candidate = web.candidate_store().load(run_id)
                self.assertEqual(candidate["evidence"]["verdict"], "NOT_RUN")
                result = stage_local_branch(history.repo_input(run_id), candidate["files"], run_id, parent=root)
                self.assertEqual(result["base"], base)
                self.assertEqual(result["issue_number"], 42)
                self.assertFalse(result["published"])
                self.assertEqual(subprocess.check_output([git.GIT, "-C", result["path"], "show", "HEAD:note.txt"]),
                                 b"Hello / Hola\n")
                self.assertEqual((source / "note.txt").read_text(), "before\n")
