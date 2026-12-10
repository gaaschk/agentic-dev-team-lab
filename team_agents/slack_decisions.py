"""Opt-in, single-owner Slack delivery and signed decision callbacks."""
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import hmac
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import parse_qsl
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

MAX_FORM = 12_288
SLACK_COMMAND = "/crew-answer"
_ID = re.compile(r"[A-Z][A-Z0-9]{2,31}\Z")
_REF = re.compile(r"[0-9a-f]{32}\Z")
_SIG = re.compile(r"v0=[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class SlackConfig:
    team: str
    owner: str
    bot: str = field(repr=False)
    secret: bytes = field(repr=False)


class SlackRejected(ValueError):
    pass


class SlackUnavailable(ValueError):
    pass


def slack_config(env):
    team, owner = (env.get(name, "") for name in ("LAB_SLACK_TEAM_ID", "LAB_SLACK_OWNER_ID"))
    bot, secret = (env.get(name, "") for name in ("LAB_SLACK_BOT_TOKEN", "LAB_SLACK_SIGNING_SECRET"))
    if (not _ID.fullmatch(team) or not team.startswith("T") or not _ID.fullmatch(owner)
            or owner[0] not in "UW" or not re.fullmatch(r"xoxb-[A-Za-z0-9-]{12,256}", bot)
            or len(secret.encode()) < 32):
        return None
    return SlackConfig(team, owner, bot, secret.encode())


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _api(config, method, fields):
    if method not in {"auth.test", "conversations.open", "chat.postMessage"}:
        raise SlackUnavailable("Slack method is not enabled.")
    request = Request("https://slack.com/api/" + method, method="POST",
                      headers={"Content-Type": "application/json; charset=utf-8",
                               "Authorization": "Bearer " + config.bot}, data=json.dumps(fields).encode())
    try:
        with build_opener(_NoRedirect()).open(request, timeout=4) as response:
            data = json.loads(response.read(65536))
    except (OSError, ValueError) as exc:
        raise SlackUnavailable("Slack could not confirm the private delivery.") from exc
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise SlackUnavailable("Slack rejected the private delivery.")
    return data


class SlackDecisions:
    def __init__(self, path, config, *, api=_api):
        self.path = Path(path)
        self.config = config
        self.api = api

    def _connect(self):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise SlackUnavailable("Slack decision state must stay in the local service workspace.")
        db = sqlite3.connect(self.path, timeout=3)
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS slack_notices (
                reference TEXT PRIMARY KEY, run_id TEXT NOT NULL, question_id TEXT NOT NULL,
                team TEXT NOT NULL, owner TEXT NOT NULL, channel TEXT,
                UNIQUE (run_id, question_id))""")
            return db
        except BaseException:
            db.close()
            raise

    def notify(self, run_id, question_id, questions):
        """Claim before sending. If confirmation is lost, never double-send."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        ref = uuid4().hex
        team, owner = self.config.team, self.config.owner
        with closing(self._connect()) as db, db:
            result = db.execute("INSERT OR IGNORE INTO slack_notices VALUES (?, ?, ?, ?, ?, NULL)",
                                (ref, run_id, question_id, team, owner))
            if result.rowcount != 1:
                return False
        identity = self.api(self.config, "auth.test", {})
        if identity.get("team_id") != team:
            raise SlackUnavailable("Slack bot belongs to a different workspace.")
        result = self.api(self.config, "conversations.open", {"users": owner})
        dm = result.get("channel")
        channel = dm.get("id", "") if isinstance(dm, dict) else ""
        if not isinstance(channel, str) or not _ID.fullmatch(channel) or not channel.startswith("D"):
            raise SlackUnavailable("Slack did not return an owner DM.")
        with closing(self._connect()) as db, db:
            db.execute("UPDATE slack_notices SET channel = ? WHERE reference = ?", (channel, ref))
        summary = "\n".join(" ".join(q.split()) for q in questions if isinstance(q, str))[:1400]
        if not summary:
            summary = "Open the Dev Team Decision Inbox."
        self.api(self.config, "chat.postMessage", {
            "channel": channel, "text": "Dev Team needs your product decision:\n" + summary
            + "\nReply in this DM with " + SLACK_COMMAND + " " + ref + " followed by your answer.",
            "mrkdwn": False, "unfurl_links": False, "unfurl_media": False,
        })
        return True

    def resolve(self, reference, channel):
        if not self.path.exists():
            return None
        with closing(self._connect()) as db:
            return db.execute("""SELECT run_id, question_id FROM slack_notices
                WHERE reference = ? AND team = ? AND owner = ? AND channel = ?""",
                (reference, self.config.team, self.config.owner, channel)).fetchone()


def validate_reply(body, headers, config, *, now=None):
    when = headers.get("X-Slack-Request-Timestamp", "")
    signature = headers.get("X-Slack-Signature", "")
    if (len(body) > MAX_FORM or not re.fullmatch(r"[0-9]{1,12}", when)
            or not _SIG.fullmatch(signature) or abs((time.time() if now is None else now) - int(when)) > 300):
        raise SlackRejected("Slack callback was not fresh or valid.")
    expected = "v0=" + hmac.new(config.secret, b"v0:" + when.encode() + b":" + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise SlackRejected("Slack callback signature did not match.")
    try:
        pairs = parse_qsl(body.decode("utf-8"), max_num_fields=24, strict_parsing=True,
                          keep_blank_values=True, errors="strict")
    except (ValueError, UnicodeError) as exc:
        raise SlackRejected("Invalid Slack form.") from exc
    fields = dict(pairs)
    channel = fields.get("channel_id", "")
    if (len(fields) != len(pairs) or fields.get("command") != SLACK_COMMAND
            or fields.get("team_id") != config.team or fields.get("user_id") != config.owner
            or not _ID.fullmatch(channel) or not channel.startswith("D")):
        raise SlackRejected("Slack callback is outside the configured owner DM.")
    ref, _, answer = fields.get("text", "").strip().partition(" ")
    answer = answer.strip()
    if not _REF.fullmatch(ref) or not 1 <= len(answer) <= 4000 or "\x00" in answer:
        raise SlackRejected("Enter a decision reference followed by your answer.")
    return ref, channel, answer

