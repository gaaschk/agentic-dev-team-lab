"""Admit signed, explicitly labeled public GitHub issues to a local task queue."""

import hashlib
import hmac
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID

MAX_BODY = 256 * 1024
MAX_QUEUE = 1000
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}\Z")
_SIGNATURE = re.compile(r"sha256=[0-9a-f]{64}\Z")


class DeliveryRejected(ValueError):
    pass


def webhook_config(environment):
    repository = environment.get("LAB_GITHUB_TASK_REPOSITORY", "").strip()
    secret = environment.get("LAB_GITHUB_WEBHOOK_SECRET", "")
    label = environment.get("LAB_GITHUB_TASK_LABEL", "agentic-team").strip()
    if not _REPO.fullmatch(repository) or len(secret.encode()) < 32 or not 1 <= len(label) <= 80:
        return None
    return repository.casefold(), secret.encode(), label


def validate_delivery(body, headers, config):
    repository, secret, label = config
    signature = headers.get("X-Hub-Signature-256", "")
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not _SIGNATURE.fullmatch(signature) or not hmac.compare_digest(signature, expected):
        raise DeliveryRejected("Invalid GitHub webhook signature.")
    event = headers.get("X-GitHub-Event")
    if event != "issues":
        return None
    try:
        delivery = str(UUID(headers.get("X-GitHub-Delivery", "")))
        payload = json.loads(body)
    except (ValueError, TypeError, AttributeError, UnicodeError) as exc:
        raise DeliveryRejected("Invalid GitHub delivery.") from exc
    if not isinstance(payload, dict):
        raise DeliveryRejected("Invalid GitHub delivery.")
    if payload.get("action") not in {"opened", "labeled"}:
        return None
    repo, issue = payload.get("repository"), payload.get("issue")
    if (not isinstance(repo, dict) or repo.get("private") is not False
            or not isinstance(repo.get("full_name"), str) or repo["full_name"].casefold() != repository):
        return None
    if not isinstance(issue, dict) or issue.get("state") != "open" or "pull_request" in issue:
        return None
    labels = issue.get("labels")
    if not isinstance(labels, list) or not any(isinstance(item, dict) and item.get("name") == label
                                               for item in labels):
        return None
    if payload["action"] == "labeled" and (not isinstance(payload.get("label"), dict)
                                          or payload["label"].get("name") != label):
        return None
    number, title = issue.get("number"), issue.get("title")
    if type(number) is not int or not 1 <= number < 2**31 or not isinstance(title, str) or not title.strip():
        raise DeliveryRejected("Invalid GitHub issue reference.")
    # Keep the title for display only. Never store or execute an issue's body as a brief.
    title = " ".join(title.split())[:160]
    return {"delivery": delivery, "repository": repository, "number": number, "title": title}


class GithubTaskQueue:
    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("GitHub task queue must stay in the local service workspace.")
        db = sqlite3.connect(self.path)
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS github_tasks (
                delivery TEXT PRIMARY KEY, repository TEXT NOT NULL,
                issue INTEGER NOT NULL, title TEXT NOT NULL,
                UNIQUE (repository, issue))""")
            return db
        except BaseException:
            db.close()
            raise

    def enqueue(self, task):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM github_tasks WHERE delivery = ? OR (repository = ? AND issue = ?)",
                          (task["delivery"], task["repository"], task["number"])).fetchone():
                return False
            if db.execute("SELECT COUNT(*) FROM github_tasks").fetchone()[0] >= MAX_QUEUE:
                raise ValueError("GitHub task queue is full.")
            db.execute("INSERT INTO github_tasks VALUES (?, ?, ?, ?)",
                       (task["delivery"], task["repository"], task["number"], task["title"]))
            return True

    def contains(self, repository, issue):
        if not self.path.exists():
            return False
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM github_tasks WHERE repository = ? AND issue = ?",
                              (repository, issue)).fetchone() is not None

    def recent(self, repository):
        if not self.path.exists():
            return []
        with closing(self._connect()) as db:
            rows = db.execute("SELECT issue, title FROM github_tasks WHERE repository = ? "
                              "ORDER BY rowid DESC LIMIT 50", (repository,)).fetchall()
        return [{"number": issue, "title": title, "url": f"https://github.com/{repository}/issues/{issue}"}
                for issue, title in rows]

