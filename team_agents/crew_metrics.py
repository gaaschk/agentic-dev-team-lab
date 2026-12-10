"""Host-owned, bounded timing history for feature-crew model attempts.

Record measurements, never prompts, responses, credentials, or generated code.
A route not seen enough on the same verified provider/model keeps its default.
"""
import math
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path

OBSERVE_CALL = ContextVar("observe_crew_model_call", default=None)
CREW_QUEUE_WAIT = ContextVar("crew_dispatch_wait", default=None)
MIN_SAMPLES = 20
RECENT_LIMIT = 40
RETENTION_SECONDS = 30 * 24 * 60 * 60
MAX_ROWS = 5000

SCHEMA = """CREATE TABLE IF NOT EXISTS model_calls (
    id INTEGER PRIMARY KEY, observed_at REAL NOT NULL, stage TEXT NOT NULL,
    requested TEXT NOT NULL, provider TEXT, model TEXT, outcome TEXT NOT NULL,
    elapsed REAL NOT NULL, timeout INTEGER NOT NULL, input_tokens INTEGER,
    output_tokens INTEGER, cost_usd REAL, queue_wait REAL)"""


def stage_group(stage):
    title = re.sub(r" \d+$", "", stage.casefold().rsplit(": ", 1)[-1])
    if "build" in title or "deliver" in title:
        return "build"
    if "repair" in title or "amend" in title:
        return "repair"
    if "check" in title or "verify" in title or "review" in title or "challenge" in title:
        return "review"
    if title == "design" or "contract" in title or "crew requests" in title:
        return "design"
    if title in {"product backlog", "feature crew staffing"}:
        return "planning"
    return "other"


def token_count(value):
    return value if type(value) is int and 0 <= value <= 100_000_000 else None


def verified_cost(value):
    return value if type(value) in (float, int) and 0 <= value <= 10_000 else None


class CrewMetrics:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    def _connect(self, *, read_only=False):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("Metrics must stay in the host workspace.")
        if read_only:
            return sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)
        db = sqlite3.connect(self.path, timeout=2)
        try:
            db.execute(SCHEMA)
            db.execute("CREATE INDEX IF NOT EXISTS model_calls_profile ON model_calls"
                       " (stage, requested, id DESC)")
            columns = "PRAGMA table_info(model_calls)"
            if not any(c[1] == "queue_wait" for c in db.execute(columns)):
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if not any(c[1] == "queue_wait" for c in db.execute(columns)):
                        db.execute("ALTER TABLE model_calls ADD COLUMN queue_wait REAL")
            return db
        except BaseException:
            db.close()
            raise

    def record(self, sample):
        if sample["requested"] == "unavailable":
            return
        now = self.clock()
        with closing(self._connect()) as db, db:
            db.execute("""INSERT INTO model_calls
                (observed_at, stage, requested, provider, model, outcome, elapsed, timeout,
                 input_tokens, output_tokens, cost_usd, queue_wait) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (now, stage_group(sample["stage"]), sample["requested"], sample["provider"], sample["model"],
                 sample["outcome"], sample["elapsed"], sample["timeout"], sample["input_tokens"],
                 sample["output_tokens"], sample["cost_usd"], sample.get("queue_wait")))
            db.execute("DELETE FROM model_calls WHERE observed_at < ? OR id <= "
                       "(SELECT MAX(id) FROM model_calls) - ?", (now - RETENTION_SECONDS, MAX_ROWS))

    def recommend(self, stage, requested, default, *, ceiling=360):
        if not self.path.exists():
            return None
        with closing(self._connect(read_only=True)) as db:
            rows = db.execute("""SELECT provider, model, outcome, elapsed FROM model_calls
                WHERE stage = ? AND requested = ? AND observed_at >= ?
                ORDER BY id DESC LIMIT ?""",
                (stage_group(stage), requested, self.clock() - RETENTION_SECONDS, RECENT_LIMIT)).fetchall()
        complete = [(p, m, elapsed) for p, m, outcome, elapsed in rows
                    if outcome == "response received" and p and m]
        if not complete:
            return None
        # The router can change providers behind the same model alias. Don't
        # generalize on mixed histories or assume which provider timed out.
        routes = Counter((p, m) for p, m, _ in complete)
        (provider, model), count = routes.most_common(1)[0]
        if count < MIN_SAMPLES or count < .9 * len(complete):
            return None
        samples = sorted(elapsed for p, m, elapsed in complete if (p, m) == (provider, model))
        p95 = samples[math.ceil(.95 * len(samples)) - 1]
        # Don't tighten the deadline in the presence of censored completions.
        timeout_floor = max((elapsed for _, _, outcome, elapsed in rows if outcome == "request timed out"),
                            default=0)
        seconds = min(ceiling, max(default, math.ceil(1.25 * max(p95, timeout_floor) + 10)))
        return {"timeout": seconds, "provider": provider, "model": model,
                "p95": round(p95, 1), "samples": count}

