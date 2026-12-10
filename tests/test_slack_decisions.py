import hashlib
import hmac
import importlib.util
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from team_agents.project_history import ProjectHistory, DECISION_TRIAGE_VERSION
from team_agents.slack_decisions import SlackDecisions, SlackUnavailable, slack_config
from test_webapp import _import_webapp

ENV = {"LAB_SLACK_TEAM_ID": "TTEST123", "LAB_SLACK_OWNER_ID": "UTEST456",
       "LAB_SLACK_BOT_TOKEN": "xoxb-fakefixture-token",
       "LAB_SLACK_SIGNING_SECRET": "local-test-secret-not-used-outside-tests"}
CALLBACK = "/connectors/slack/answer"
DM = "DTEST789"


def signed(config, reference, *, user=None, channel=DM, timestamp=None, answer="Support both formats."):
    when = str(int(time.time()) if timestamp is None else timestamp)
    body = urlencode({"team_id": config.team, "user_id": user or config.owner, "channel_id": channel,
                      "command": "/crew-answer", "text": reference + " " + answer}).encode()
    signature = hmac.new(config.secret, b"v0:" + when.encode() + b":" + body, hashlib.sha256).hexdigest()
    return body, {"X-Slack-Request-Timestamp": when, "X-Slack-Signature": "v0=" + signature}


class SlackDeliveryTests(unittest.TestCase):
    def test_owner_dm_delivery_claimed_once_and_no_workspace_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = slack_config(ENV)
            api = Mock(side_effect=[{"team_id": config.team}, {"channel": {"id": DM}}, {"ok": True}])
            bridge = SlackDecisions(Path(tmp) / "slack.db", config, api=api)
            self.assertTrue(bridge.notify("r", "q", ["Which shape?"]))
            self.assertFalse(bridge.notify("r", "q", ["Which shape?"]))
            self.assertEqual([c.args[1] for c in api.call_args_list],
                             ["auth.test", "conversations.open", "chat.postMessage"])
            self.assertEqual(api.call_args_list[1].args[2], {"users": config.owner})
            message = api.call_args.args[2]
            self.assertEqual(message["channel"], DM)
            self.assertFalse(message["mrkdwn"])
            self.assertFalse(message["unfurl_links"])
            reference = message["text"].split("/crew-answer ")[1].split()[0]
            self.assertEqual(bridge.resolve(reference, DM), ("r", "q"))
            self.assertIsNone(bridge.resolve(reference, "DOTHER999"))
            api.reset_mock(side_effect=True)
            api.return_value = {"team_id": "TOTHER000"}
            with self.assertRaises(SlackUnavailable):
                bridge.notify("r", "other-q", ["Other question"])
            self.assertEqual(api.call_count, 1)


@unittest.skipUnless(importlib.util.find_spec("flask"), "Flask not installed")
class SlackReplyTests(unittest.TestCase):
    def test_only_configured_owner_and_notice_dm_can_save_a_reply_once(self):
        web = _import_webapp()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, ENV, clear=True):
            config = slack_config(os.environ)
            root = Path(tmp)
            history = ProjectHistory(root / "history.db")
            run_id = history.start("Use a safe product brief.", "", workflow="feature-crews")
            history.update(run_id, "waiting")
            question = "f" * 64
            history.ask_decision(run_id, question, {"issues": {"web": ["Which output format?"]},
                                                   "blocked_features": ["web"],
                                                   "triage_version": DECISION_TRIAGE_VERSION})
            api = Mock(side_effect=[{"team_id": config.team}, {"channel": {"id": DM}}, {"ok": True}])
            bridge = SlackDecisions(root / "slack_decisions.sqlite3", config, api=api)
            bridge.notify(run_id, question, ["Which output format?"])
            ref = api.call_args.args[2]["text"].split("/crew-answer ")[1].split()[0]
            continued = threading.Event()
            with (patch.object(web, "project_history", history),
                  patch.object(web, "continue_waiting", side_effect=lambda _: continued.set()) as resume):
                client = web.app.test_client()
                for args in ({"user": "UOTHER000"}, {"timestamp": int(time.time()) - 301}):
                    body, headers = signed(config, ref, **args)
                    self.assertEqual(client.post(CALLBACK, data=body, headers=headers).status_code, 401)
                body, headers = signed(config, ref, channel="DOTHER999")
                self.assertIn("closed or unavailable", client.post(CALLBACK, data=body, headers=headers)
                              .get_json()["text"])
                self.assertIsNone(history.decisions(run_id)[0]["answer"])
                body, headers = signed(config, ref)
                response = client.post(CALLBACK, data=body, headers=headers)
                self.assertEqual(response.get_json()["response_type"], "ephemeral")
                self.assertIn("Decision saved", response.get_json()["text"])
                self.assertTrue(continued.wait(2))
                self.assertEqual(history.decisions(run_id)[0]["answer"], "Support both formats.")
                self.assertIn("closed or unavailable", client.post(CALLBACK, data=body, headers=headers)
                              .get_json()["text"])
                resume.assert_called_once_with(run_id)

    def test_disabled_is_not_found(self):
        web = _import_webapp()
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(web.app.test_client().post(CALLBACK).status_code, 404)

