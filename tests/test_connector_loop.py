"""Signed connector rehearsal against real local run storage and a disposable Git repo."""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from team_agents.project_history import ProjectHistory
from team_agents.slack_decisions import SlackDecisions, slack_config
from team_agents.stage_repo_branch import stage_local_branch
import test_github_tasks as github
import test_slack_decisions as slack
import test_stage_repo_branch as git
from test_webapp import _import_webapp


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

    def test_issue_question_reply_and_isolated_branch_share_one_run(self):
        web = _import_webapp()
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
                    raise web.WaitingForDecision()
                self.assertEqual(reconciliation_note, answer)
                self.assertEqual(checkpoint.completed("prepare", digest), {"note": "prepared"})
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
                  patch.object(web, "slack_decisions", return_value=bridge),
                  patch("team_agents.stage_repo_branch._fetch", side_effect=fixture_fetch)):
                client = web.app.test_client()
                for expected in (True, False):
                    body, headers = github.signed(github.event())
                    self.assertEqual(client.post(github.WEBHOOK, data=body, headers=headers)
                                     .get_json(), {"queued": expected})
                self.assertEqual(len(client.get(github.TASKS).get_json()["tasks"]), 1)
                self.assertEqual(client.post("/start", json={"goal": brief, "workflow": "feature-crews",
                    "repo": {"url": "https://github.com/gaaschk/project", "commit": base,
                             "paths": ["note.txt"], "issue_number": 42}}).status_code, 200)
                state = wait_for(lambda: (data if (data := client.get("/state").get_json()).get("done")
                                          and data["outcome"] == "waiting" else None))
                run_id = state["run_id"]
                message = wait_for(lambda: api.call_args.args[2] if api.call_count == 3 else None)
                self.assertEqual(message["channel"], slack.DM)
                reference = message["text"].split("/crew-answer ")[1].split()[0]
                wait_for(lambda: bridge.resolve(reference, slack.DM))
                wrong, bad_headers = slack.signed(slack_settings, reference, user="UOTHER000", answer=answer)
                self.assertEqual(client.post(slack.CALLBACK, data=wrong, headers=bad_headers).status_code, 401)
                self.assertIsNone(history.decisions(run_id)[0]["answer"])
                body, headers = slack.signed(slack_settings, reference, answer=answer)
                self.assertIn("Decision saved", client.post(slack.CALLBACK, data=body, headers=headers)
                              .get_json()["text"])
                wait_for(lambda: (client.get("/state").get_json().get("outcome") == "completed"
                                  and history.get(run_id)["status"] == "completed"))
                self.assertEqual(phases, [run_id, run_id])
                self.assertEqual(history.decisions(run_id)[0]["answer"], answer)
                self.assertIn("closed or unavailable", client.post(slack.CALLBACK, data=body, headers=headers)
                              .get_json()["text"])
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
