import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from team_agents.project_history import ProjectHistory
from test_webapp import _import_webapp

SECRET = "test-only-" + "z" * 32
CONFIG = {"LAB_GITHUB_TASK_REPOSITORY": "gaaschk/project",
          "LAB_GITHUB_WEBHOOK_SECRET": SECRET, "LAB_GITHUB_TASK_LABEL": "agentic-team"}
WEBHOOK = "/connectors/github/webhook"
TASKS = "/connectors/github/tasks"


def signed(payload, delivery=None):
    body = json.dumps(payload).encode()
    signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return body, {"X-Hub-Signature-256": "sha256=" + signature, "X-GitHub-Event": "issues",
                  "X-GitHub-Delivery": delivery or str(uuid4())}


def event(*, repo="gaaschk/project", private=False, label="agentic-team"):
    return {"action": "opened", "repository": {"full_name": repo, "private": private},
            "issue": {"state": "open", "number": 42, "title": "Refine the greeting",
                      "body": "not stored or followed", "labels": [{"name": label}]}}


@unittest.skipUnless(importlib.util.find_spec("flask"), "Flask not installed")
class GithubTaskTests(unittest.TestCase):
    def test_disabled_requires_no_database(self):
        web = _import_webapp()
        with patch.dict(os.environ, {}, clear=True):
            client = web.app.test_client()
            self.assertEqual(client.post(WEBHOOK).status_code, 404)
            self.assertEqual(client.get(TASKS).get_json(), {"enabled": False, "tasks": []})

    def test_only_signed_labeled_public_issue_queues_and_replays_once(self):
        web = _import_webapp()
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(web, "project_history", ProjectHistory(Path(tmp) / "projects.sqlite3")),
              patch.dict(os.environ, CONFIG), patch.object(web, "start_run") as start):
            client = web.app.test_client()
            body, headers = signed(event())
            self.assertEqual(client.post(WEBHOOK, data=body).status_code, 401)
            self.assertFalse(client.get(TASKS).get_json()["tasks"])
            for excluded in (event(repo="elsewhere/project"), event(private=True), event(label="triage")):
                excluded_body, excluded_headers = signed(excluded)
                response = client.post(WEBHOOK, data=excluded_body, headers=excluded_headers)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.get_json(), {"queued": False})
            self.assertEqual(client.post(WEBHOOK, data=body, headers=headers).get_json(), {"queued": True})
            self.assertEqual(client.post(WEBHOOK, data=body, headers=headers).get_json(), {"queued": False})
            repeat, other_delivery = signed(event())
            self.assertEqual(client.post(WEBHOOK, data=repeat, headers=other_delivery).get_json(),
                             {"queued": False})
            self.assertEqual(web.app.test_client().get(TASKS).get_json(),
                             {"enabled": True, "tasks": [{"number": 42, "title": "Refine the greeting",
                                                          "url": "https://github.com/gaaschk/project/issues/42"}]})
            start.assert_not_called()
            repo = {"url": "https://github.com/gaaschk/project", "commit": "a" * 40,
                    "paths": ["README.md"], "issue_number": 42}
            snapshot = {"repository": "gaaschk/project", "commit": "a" * 40, "files": []}
            with patch.object(web, "load_public_snapshot", return_value=snapshot) as reader:
                start.return_value = (True, None)
                good = {"goal": "Review the greeting independently.", "workflow": "feature-crews", "repo": repo}
                bad = {**good, "repo": {**repo, "issue_number": 19}}
                self.assertEqual(client.post("/start", json=bad).status_code, 400)
                reader.assert_not_called()
                self.assertEqual(client.post("/start", json=good).status_code, 200)
                self.assertEqual(start.call_args.kwargs["repo_snapshot"]["issue_number"], 42)
                self.assertEqual(start.call_args.args[0], "Review the greeting independently.")

