"""Local history of submitted projects so a person can retry one. Lives in the
git-ignored .agents/ folder, outside every agent workspace, and is never sent
to an agent or over the network. A retry is a new run with a new ID that links
back to its parent; older rows and their output are never reopened or changed."""

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parents[1] / ".agents" / "project_history.sqlite3"
# "rejected" is a person's deliberate "no" at an approval gate: not a failure.
STATUSES = ("started", "running", "completed", "stopped", "failed", "rejected", "waiting")
DECISION_TRIAGE_VERSION = 3
FIELDS = ("id", "parent_id", "brief", "output_root", "autonomous", "auto_retry",
          "status", "run_path", "created_at", "updated_at", "workflow", "example", "integration_checks")

SCHEMA = """CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, parent_id TEXT, brief TEXT NOT NULL, output_root TEXT NOT NULL,
    autonomous INTEGER NOT NULL, auto_retry INTEGER NOT NULL, status TEXT NOT NULL,
    run_path TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    workflow TEXT NOT NULL DEFAULT 'release', example TEXT, integration_checks TEXT)"""


def _now():
    return datetime.now(timezone.utc).isoformat()


class ProjectHistory:
    def __init__(self, path=DEFAULT_PATH):
        self.path = Path(path)

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        try:
            db.execute(SCHEMA)
            columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
            if not {"workflow", "example", "integration_checks"} <= columns:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
                    if "workflow" not in columns:
                        db.execute("ALTER TABLE runs ADD COLUMN workflow TEXT NOT NULL DEFAULT 'release'")
                    if "example" not in columns:
                        db.execute("ALTER TABLE runs ADD COLUMN example TEXT")
                    if "integration_checks" not in columns:
                        db.execute("ALTER TABLE runs ADD COLUMN integration_checks TEXT")
            return db
        except sqlite3.Error:
            db.close()
            raise

    def _row(self, values):
        row = dict(zip(FIELDS, values))
        row["autonomous"], row["auto_retry"] = bool(row["autonomous"]), bool(row["auto_retry"])
        raw_checks = row["integration_checks"]
        row["integration_checks"] = json.loads(raw_checks) if raw_checks is not None else None
        return row

    def start(self, brief, output_root, autonomous=False, auto_retry=False, parent_id=None,
              *, workflow="release", example=None, integration_checks=None, repo_snapshot=None):
        """Record a fresh run and return its new ID. Pass parent_id for a retry."""
        if parent_id is not None and self.get(parent_id) is None:
            raise KeyError(parent_id)
        run_id, now = str(uuid.uuid4()), _now()
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO runs (" + ", ".join(FIELDS) + ")"
                " VALUES (?, ?, ?, ?, ?, ?, 'started', NULL, ?, ?, ?, ?, ?)",
                (run_id, parent_id, brief, str(output_root), bool(autonomous),
                 bool(auto_retry), now, now, workflow, example,
                 json.dumps(integration_checks) if integration_checks is not None else None))
            if repo_snapshot is not None:
                self._repo_inputs(db)
                db.execute("INSERT INTO run_repo_inputs VALUES (?, ?)", (run_id, json.dumps(repo_snapshot)))
        return run_id

    def _repo_inputs(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS run_repo_inputs (
            run_id TEXT PRIMARY KEY, snapshot TEXT NOT NULL)""")

    def repo_input(self, run_id):
        with closing(self._connect()) as db:
            self._repo_inputs(db)
            row = db.execute("SELECT snapshot FROM run_repo_inputs WHERE run_id = ?", (run_id,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def retry(self, run_id):
        """Start a new run with the same inputs as run_id, linked back to it."""
        old = self.get(run_id)
        if old is None:
            raise KeyError(run_id)
        return self.start(old["brief"], old["output_root"], old["autonomous"],
                          old["auto_retry"], parent_id=run_id, workflow=old["workflow"], example=old["example"],
                          integration_checks=old["integration_checks"], repo_snapshot=self.repo_input(run_id))

    def update(self, run_id, status, run_path=None):
        """Set a run's status, and its output folder once known."""
        if status not in STATUSES:
            raise ValueError(f"unknown status: {status}")
        with closing(self._connect()) as db, db:
            changed = db.execute(
                "UPDATE runs SET status = ?, run_path = COALESCE(?, run_path), updated_at = ?"
                " WHERE id = ?",
                (status, None if run_path is None else str(run_path), _now(), run_id)).rowcount
        if not changed:
            raise KeyError(run_id)

    def get(self, run_id):
        with closing(self._connect()) as db:
            values = db.execute(f"SELECT {', '.join(FIELDS)} FROM runs WHERE id = ?",
                                (str(run_id),)).fetchone()
        return values and self._row(values)

    def recent(self, limit=50):
        """Runs newest first."""
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {', '.join(FIELDS)} FROM runs"
                              " ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
        return [self._row(values) for values in rows]

    def _questions(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS decision_questions (
            id TEXT NOT NULL, run_id TEXT NOT NULL, details TEXT NOT NULL,
            answer TEXT, created_at TEXT NOT NULL, PRIMARY KEY (run_id, id))""")

    def _reviews(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS decision_reviews (
            run_id TEXT NOT NULL, question_id TEXT NOT NULL, reviewed_at TEXT NOT NULL,
            PRIMARY KEY (run_id, question_id))""")

    def claim_decision_review(self, run_id, expected):
        """Claim an unchanged, unanswered legacy Inbox batch before starting re-review."""
        with closing(self._connect()) as db, db:
            self._questions(db)
            self._reviews(db)
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT q.id, q.details FROM decision_questions q
                WHERE q.run_id = ? AND q.answer IS NULL AND NOT EXISTS (
                    SELECT 1 FROM decision_reviews d WHERE d.run_id = q.run_id AND d.question_id = q.id
                )""", (run_id,)).fetchall()
            if ({qid for qid, _ in rows} != set(expected)
                    or any(json.loads(details).get("triage_version", 0) >= DECISION_TRIAGE_VERSION for _, details in rows)):
                return False
            return bool(db.execute("""UPDATE runs SET status = 'running', updated_at = ?
                WHERE id = ? AND status IN ('waiting', 'running') AND workflow = 'feature-crews'
                """, (_now(), run_id)).rowcount)

    def ask_decision(self, run_id, question_id, details, *, replaces=()):
        """Publish a genuine replacement and archive old questions in one transaction.
        A return with no product question archives originals without fabricating answers."""
        with closing(self._connect()) as db, db:
            self._questions(db)
            self._reviews(db)
            if question_id is not None:
                db.execute("INSERT OR IGNORE INTO decision_questions VALUES (?, ?, ?, NULL, ?)",
                           (question_id, run_id, json.dumps(details), _now()))
            db.executemany("""INSERT OR IGNORE INTO decision_reviews
                SELECT run_id, id, ? FROM decision_questions
                WHERE run_id = ? AND id = ? AND answer IS NULL""",
                [(_now(), run_id, previous) for previous in replaces])

    def decisions(self, run_id=None):
        with closing(self._connect()) as db:
            self._questions(db)
            self._reviews(db)
            sql = """SELECT q.id, q.run_id, q.details, q.answer, r.status,
                            substr(r.brief, 1, 200), d.reviewed_at
                       FROM decision_questions q JOIN runs r ON q.run_id = r.id
                       LEFT JOIN decision_reviews d ON d.run_id = q.run_id AND d.question_id = q.id"""
            if run_id is None:
                rows = db.execute(sql + " WHERE r.status IN ('running', 'waiting', 'started') "
                                  "AND d.reviewed_at IS NULL ORDER BY q.created_at, q.rowid").fetchall()
            else:
                rows = db.execute(sql + " WHERE q.run_id = ? ORDER BY q.created_at, q.rowid",
                                  (run_id,)).fetchall()
        return [{"id": qid, "run_id": rid, "details": json.loads(details),
                 "answer": answer, "status": status, "project": brief.splitlines()[0] if brief else "",
                 "reviewed_at": reviewed_at}
                for qid, rid, details, answer, status, brief, reviewed_at in rows]

    def answer_decision(self, run_id, question_id, answer):
        with closing(self._connect()) as db, db:
            self._questions(db)
            self._reviews(db)
            return bool(db.execute("""
                UPDATE decision_questions SET answer = ?
                 WHERE run_id = ? AND id = ? AND answer IS NULL AND NOT EXISTS (
                    SELECT 1 FROM decision_reviews d WHERE d.run_id = decision_questions.run_id
                    AND d.question_id = decision_questions.id
                 ) AND EXISTS (
                    SELECT 1 FROM runs WHERE id = ? AND (status = 'waiting' OR
                      (status IN ('running', 'started') AND json_extract(details, '$.triage_version') >= ?))
                 )""", (answer, run_id, question_id, run_id, DECISION_TRIAGE_VERSION)).rowcount)

    def _templates(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS project_templates (
            id TEXT PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE NOT NULL,
            body TEXT NOT NULL, created_at TEXT NOT NULL)""")

    def save_template(self, run_id, name):
        project = self.get(run_id)
        if not project or project["workflow"] != "feature-crews":
            raise ValueError("Only a saved Feature Crews project can become a template.")
        snapshot = {key: project[key] for key in ("brief", "example", "integration_checks")}
        encoded = json.dumps(snapshot, ensure_ascii=False)
        if len(encoded.encode()) > 320 * 1024:
            raise ValueError("The template is too large.")
        template_id = str(uuid.uuid4())
        with closing(self._connect()) as db, db:
            self._templates(db)
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM project_templates").fetchone()[0] >= 40:
                raise ValueError("The template library is full.")
            try:
                db.execute("INSERT INTO project_templates VALUES (?, ?, ?, ?)",
                           (template_id, name, encoded, _now()))
            except sqlite3.IntegrityError:
                raise ValueError("A template with this name already exists.") from None
        return template_id

    def templates(self):
        with closing(self._connect()) as db:
            self._templates(db)
            return [{"id": template_id, "name": name} for template_id, name in
                    db.execute("SELECT id, name FROM project_templates ORDER BY name COLLATE NOCASE")]

    def template(self, template_id):
        with closing(self._connect()) as db:
            self._templates(db)
            row = db.execute("SELECT name, body FROM project_templates WHERE id = ?", (str(template_id),)).fetchone()
        return {"name": row[0], **json.loads(row[1])} if row else None

    def stop_waiting(self, run_id):
        with closing(self._connect()) as db, db:
            return bool(db.execute("UPDATE runs SET status = 'stopped', updated_at = ? "
                                   "WHERE id = ? AND status = 'waiting'",
                                   (_now(), run_id)).rowcount)
