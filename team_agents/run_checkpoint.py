"""Private, versioned checkpoints that let an interrupted feature-crew run resume
under its own run ID. A sibling of project history in the git-ignored .agents/
folder: never inside an agent workspace, never sent to an agent or the network.

Only validated stage replies and completed human/autonomous approvals are kept,
each keyed by run ID, stage identity and the exact input or artifact digest.
Every outbound model call reserves budget in a committed transaction first, so
calls a crash left unfinished still count after a resume."""

import fcntl
import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

VERSION = 1
# Outbound model calls per feature-crew run, including corrections and calls a
# crash or Stop left unfinished. A full six-feature run with every bounded round
# and correction stays well under this.
MAX_CREW_MODEL_CALLS = 200

SCHEMA = (
    """CREATE TABLE crew_calls (
        id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, stage TEXT NOT NULL,
        input_digest TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN ('reserved', 'done')),
        result TEXT, result_digest TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    "CREATE INDEX crew_calls_run ON crew_calls (run_id)",
    "CREATE UNIQUE INDEX crew_calls_done ON crew_calls (run_id, stage, input_digest) WHERE state = 'done'",
    """CREATE TABLE crew_approvals (
        run_id TEXT NOT NULL, gate TEXT NOT NULL, artifact_digest TEXT NOT NULL,
        approved_at TEXT NOT NULL, PRIMARY KEY (run_id, gate, artifact_digest))""",
)


# Optional additive table: existing v1 stores (and older app versions) remain usable.
HANDOFF_SCHEMA = """CREATE TABLE IF NOT EXISTS crew_handoff_events (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, event_digest TEXT NOT NULL,
    event TEXT NOT NULL, UNIQUE (run_id, event_digest))"""


# Optional additive table: the run's known model spend, so Resume and Recovery keep
# counting toward the same dollar limit. Older stores without it report nothing spent.
SPEND_SCHEMA = """CREATE TABLE IF NOT EXISTS crew_spend (
    run_id TEXT PRIMARY KEY, cost_usd REAL NOT NULL, unknown_calls INTEGER NOT NULL)"""


class CheckpointError(ValueError):
    """The checkpoint is missing, from another version, or failed its integrity check."""


def canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise CheckpointError("Checkpoint values must be plain JSON.") from exc


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def run_key(run_id):
    """One spelling per run: the UUID's hex. Anything else is refused."""
    try:
        parsed = UUID(run_id) if isinstance(run_id, str) else None
    except ValueError:
        parsed = None
    if parsed is None or run_id not in (parsed.hex, str(parsed)):
        raise CheckpointError("Invalid run ID.")
    return parsed.hex


def _now():
    return datetime.now(timezone.utc).isoformat()


class RunCheckpoint:
    def __init__(self, path, run_id, *, limit=MAX_CREW_MODEL_CALLS):
        self.path = Path(path)
        self.run_id = run_key(run_id)
        self.limit = limit

    @contextmanager
    def _transaction(self):
        """One connection, one IMMEDIATE transaction: committed or rolled back."""
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise CheckpointError("Checkpoint store must not be a symlink.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30, isolation_level=None)) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0 and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                    for statement in SCHEMA:
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version = {VERSION}")
                elif version != VERSION:
                    raise CheckpointError(f"Unsupported checkpoint version {version}.")
                yield db
                db.execute("COMMIT")
            except BaseException as exc:
                try:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                if isinstance(exc, sqlite3.DatabaseError):
                    raise CheckpointError(f"Checkpoint store is unreadable ({exc}).") from exc
                raise

    @staticmethod
    def _load(text, expected):
        if not isinstance(text, str) or hashlib.sha256(text.encode("utf-8")).hexdigest() != expected:
            raise CheckpointError("A saved reply failed its integrity check.")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise CheckpointError("A saved reply is not valid JSON.") from exc

    def completed(self, stage, input_digest):
        """The validated reply for exactly this stage and input, or None."""
        with self._transaction() as db:
            row = db.execute("SELECT result, result_digest FROM crew_calls WHERE run_id = ? AND stage = ?"
                             " AND input_digest = ? AND state = 'done'",
                             (self.run_id, stage, input_digest)).fetchone()
        return None if row is None else self._load(*row)

    def reserve(self, stage, input_digest):
        """Commit one unit of budget before an outbound call; refuse once spent."""
        with self._transaction() as db:
            used = db.execute("SELECT COUNT(*) FROM crew_calls WHERE run_id = ?",
                              (self.run_id,)).fetchone()[0]
            if used >= self.limit:
                raise SystemExit(f"Model-call budget reached ({used} of {self.limit} calls for this run, "
                                 "including unfinished ones). No more calls were started.")
            now = _now()
            return db.execute("INSERT INTO crew_calls (run_id, stage, input_digest, state, created_at,"
                              " updated_at) VALUES (?, ?, ?, 'reserved', ?, ?)",
                              (self.run_id, stage, input_digest, now, now)).lastrowid

    def complete(self, reservation, result):
        text = canonical(result)
        with self._transaction() as db:
            try:
                db.execute("UPDATE crew_calls SET state = 'done', result = ?, result_digest = ?, updated_at = ?"
                           " WHERE id = ? AND run_id = ? AND state = 'reserved'",
                           (text, hashlib.sha256(text.encode("utf-8")).hexdigest(), _now(),
                            reservation, self.run_id))
            except sqlite3.IntegrityError:
                pass  # The same stage and input already finished; that reply stays authoritative.

    def approved(self, gate, artifact_digest):
        with self._transaction() as db:
            return db.execute("SELECT 1 FROM crew_approvals WHERE run_id = ? AND gate = ?"
                              " AND artifact_digest = ?", (self.run_id, gate, artifact_digest)).fetchone() is not None

    def record_approval(self, gate, artifact_digest):
        """Only a completed "yes" is kept; a rejection or unanswered prompt never is."""
        with self._transaction() as db:
            db.execute("INSERT OR IGNORE INTO crew_approvals VALUES (?, ?, ?, ?)",
                       (self.run_id, gate, artifact_digest, _now()))

    def record_handoff(self, event):
        """Append a transition once, including the exact handoff inputs in its identity."""
        value = canonical(event)
        with self._transaction() as db:
            db.execute(HANDOFF_SCHEMA)
            return db.execute("INSERT OR IGNORE INTO crew_handoff_events (run_id, event_digest, event)"
                              " VALUES (?, ?, ?)", (self.run_id, digest(event), value)).rowcount == 1

    def handoff_events(self):
        """Replay in commit order; older checkpoints have no handoff history."""
        if not self.path.exists():
            return []
        with self._transaction() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                              " AND name = 'crew_handoff_events'").fetchone():
                return []
            rows = db.execute("SELECT event, event_digest FROM crew_handoff_events"
                              " WHERE run_id = ? ORDER BY id", (self.run_id,)).fetchall()
        return [self._load(*row) for row in rows]

    def spend(self):
        """(known cost in USD, calls that reported no cost) recorded for this run."""
        if not self.path.exists():
            return 0.0, 0
        with self._transaction() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                              " AND name = 'crew_spend'").fetchone():
                return 0.0, 0
            row = db.execute("SELECT cost_usd, unknown_calls FROM crew_spend WHERE run_id = ?",
                             (self.run_id,)).fetchone()
        return (float(row[0]), int(row[1])) if row else (0.0, 0)

    def add_spend(self, cost):
        """Add one completed call's reported cost, or count it as unknown (None)."""
        known, unknown = (0.0, 1) if cost is None else (float(cost), 0)
        with self._transaction() as db:
            db.execute(SPEND_SCHEMA)
            db.execute("INSERT INTO crew_spend (run_id, cost_usd, unknown_calls) VALUES (?, ?, ?)"
                       " ON CONFLICT (run_id) DO UPDATE SET cost_usd = cost_usd + excluded.cost_usd,"
                       " unknown_calls = unknown_calls + excluded.unknown_calls",
                       (self.run_id, known, unknown))

    def saved(self):
        """How many validated replies this run kept, without reading them (for listings)."""
        if not self.path.exists():
            return 0
        with self._transaction() as db:
            return db.execute("SELECT COUNT(*) FROM crew_calls WHERE run_id = ? AND state = 'done'",
                              (self.run_id,)).fetchone()[0]

    def has_budget(self):
        """A resume must not reset the original run's model-call budget."""
        if not self.path.exists():
            return False
        with self._transaction() as db:
            used = db.execute("SELECT COUNT(*) FROM crew_calls WHERE run_id = ?",
                              (self.run_id,)).fetchone()[0]
        return used < self.limit

    def seed_recovery(self, child_run_id, *, retry_stage):
        """Copy exact-input replies into a new run, charging all prior attempts.

        No approvals, decisions or handoff records transfer. Excluded and unfinished
        calls still count against the inherited budget, but their replies are not
        available to the child. The caller decides which stages need fresh work.
        """
        child = run_key(child_run_id)
        if child == self.run_id or not self.path.exists():
            raise CheckpointError("Recovery needs a separate run and an existing checkpoint.")
        with self._transaction() as db:
            parent_rows = db.execute(
                "SELECT stage, input_digest, state, result, result_digest, created_at, updated_at "
                "FROM crew_calls WHERE run_id = ? ORDER BY id", (self.run_id,)).fetchall()
            if not parent_rows or len(parent_rows) >= self.limit:
                raise CheckpointError("Recovery needs a checkpoint with model-call budget remaining.")
            for table in ("crew_calls", "crew_approvals"):
                if db.execute(f"SELECT 1 FROM {table} WHERE run_id = ? LIMIT 1", (child,)).fetchone():
                    raise CheckpointError("This recovery run already has checkpoint state.")

            seeded = []
            reused = 0
            for stage, key, state, result, result_digest, created, updated in parent_rows:
                if state == "done":
                    self._load(result, result_digest)
                    if retry_stage(stage):
                        state, result, result_digest = "reserved", None, None
                    else:
                        reused += 1
                seeded.append((child, stage, key, state, result, result_digest, created, updated))
            if not reused:
                raise CheckpointError("No validated replies can be reused for recovery.")
            db.executemany(
                "INSERT INTO crew_calls "
                "(run_id, stage, input_digest, state, result, result_digest, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", seeded)
            # Like the call budget, the parent's spend counts toward the recovery's limit.
            db.execute(SPEND_SCHEMA)
            db.execute("INSERT OR IGNORE INTO crew_spend (run_id, cost_usd, unknown_calls)"
                       " SELECT ?, cost_usd, unknown_calls FROM crew_spend WHERE run_id = ?",
                       (child, self.run_id))
        return reused

    def verify(self):
        """Check every saved reply before a resume starts; return how many are reusable."""
        if not self.path.exists():
            return 0
        with self._transaction() as db:
            rows = db.execute("SELECT result, result_digest FROM crew_calls WHERE run_id = ?"
                              " AND state = 'done'", (self.run_id,)).fetchall()
        for row in rows:
            self._load(*row)
        return len(rows)


class RunLease:
    """An exclusive per-run lock the operating system drops when the process exits,
    so a crashed server never blocks a resume and two servers never run one ID."""

    def __init__(self, root, run_id):
        self.root = Path(root)
        self.path = self.root / (run_key(run_id) + ".lock")
        self.fd = None

    def acquire(self):
        if self.root.is_symlink():
            raise CheckpointError("Run lock folder must not be a symlink.")
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # ponytail: POSIX only, like the QA sandbox
        except BlockingIOError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def held_elsewhere(self):
        """True while another open lease (any process) holds this run."""
        if not self.path.exists():
            return False
        probe = RunLease(self.root, self.path.stem)
        if probe.acquire():
            probe.release()
            return False
        return True
