"""Host-owned, bounded timing history for feature-crew model attempts.

Record measurements, never prompts, responses, credentials, or generated code.
A route not seen enough on the same verified provider/model keeps its default.
"""
import math
import re
import sqlite3
import time
from collections import Counter, defaultdict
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

    def timing_report(self, *, days=7, groups=25):
        """Summarize bounded, host-owned observations without rewriting SQLite."""
        if type(days) is not int or not 1 <= days <= 30 or type(groups) is not int or not 1 <= groups <= 100:
            raise ValueError("Choose a lookback of 1–30 days and 1–100 groups.")
        summary = {"days": days, "attempts": 0, "groups": [],
                   "provider_inference_seconds": None,
                   "notes": ("Dispatch wait is local worker queue time; router round trip includes routing, "
                             "network, and upstream work. Upstream inference alone is not available. "
                             "Dispatch wait is repeated for retries within a task; spend is reported only "
                             "for attempts with recorded cost.")}
        if not self.path.exists():
            return summary
        with closing(self._connect(read_only=True)) as db:
            columns = {c[1] for c in db.execute("PRAGMA table_info(model_calls)")}
            queue = "queue_wait" if "queue_wait" in columns else "NULL"
            rows = db.execute(f"""SELECT stage, requested, provider, model, outcome, elapsed, cost_usd, {queue}
                FROM model_calls WHERE observed_at >= ? ORDER BY id DESC LIMIT ?""",
                (self.clock() - days * 24 * 60 * 60, MAX_ROWS)).fetchall()

        def route(value):
            return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+~-]{0,199}", value) else None

        def duration(value):
            return type(value) in (float, int) and 0 <= value <= RETENTION_SECONDS

        def percentile(values):
            values = sorted(values)
            return {"samples": len(values),
                    "p50": round(values[math.ceil(.5 * len(values)) - 1], 3) if values else None,
                    "p95": round(values[math.ceil(.95 * len(values)) - 1], 3) if values else None}

        by_group = defaultdict(list)
        stages = {"build", "repair", "review", "design", "planning", "other"}
        for stage, requested, provider, model, outcome, elapsed, cost, wait in rows:
            provider, model = route(provider), route(model)
            if not provider or not model:
                provider = model = None
            key = (stage if stage in stages else "other", route(requested) or "unavailable", provider, model)
            by_group[key].append((outcome, elapsed, verified_cost(cost) if provider else None, wait))
        summary["attempts"] = len(rows)
        summary["group_count"] = len(by_group)
        for (stage, requested, provider, model), attempts in sorted(by_group.items(), key=lambda item: (
                -len(item[1]), *(field or "" for field in item[0])))[:groups]:
            complete = [elapsed for outcome, elapsed, _, _ in attempts
                        if outcome == "response received" and duration(elapsed)]
            timed_out = sum(outcome in {"request timed out", "connection timed out", "router returned HTTP 504",
                                        "router returned HTTP 522", "router returned HTTP 524"}
                            for outcome, *_ in attempts)
            completed = sum(outcome == "response received" for outcome, *_ in attempts)
            costs = [cost for _, _, cost, _ in attempts if cost is not None]
            summary["groups"].append({
                "stage_family": stage, "requested_route": requested, "provider": provider, "model": model,
                "attempts": len(attempts), "responses_received": completed, "timeouts": timed_out,
                "other_failures": len(attempts) - completed - timed_out,
                "successful_router_round_trip_s": percentile(complete),
                "local_dispatch_wait_s": percentile([wait for *_, wait in attempts if duration(wait)]),
                "known_cost_usd": round(math.fsum(costs), 8) if costs else None,
                "cost_samples": len(costs),
            })
        return summary

    def recommend(self, stage, requested, default, *, ceiling=360):
        if not self.path.exists():
            return None
        with closing(self._connect(read_only=True)) as db:
            rows = db.execute("""SELECT provider, model, outcome, elapsed FROM model_calls
                WHERE stage = ? AND requested = ? AND observed_at >= ?
                ORDER BY id DESC LIMIT ?""",
                (stage_group(stage), requested, self.clock() - RETENTION_SECONDS, RECENT_LIMIT)).fetchall()
        # Successful but unverified replies still count in the stability
        # denominator. Dropping them could make a minority route appear stable.
        successful = [(p, m, elapsed) for p, m, outcome, elapsed in rows
                      if outcome == "response received"]
        complete = [(p, m, elapsed) for p, m, elapsed in successful
                    if p and m and type(elapsed) in (int, float) and 0 <= elapsed <= RETENTION_SECONDS]
        if not complete:
            return None
        routes = Counter((p, m) for p, m, _ in complete)
        (provider, model), count = routes.most_common(1)[0]
        if count < MIN_SAMPLES or count * 10 < 9 * len(successful):
            return None
        samples = sorted(elapsed for p, m, elapsed in complete if (p, m) == (provider, model))
        p95 = samples[math.ceil(.95 * len(samples)) - 1]
        # Censored calls can only set a floor for their verified route. Local
        # timeouts normally have no upstream headers; don't attribute those
        # delays, or another provider's delays, to the dominant route.
        timeout_floor = max((elapsed for p, m, outcome, elapsed in rows
                             if (p, m) == (provider, model) and outcome == "request timed out"
                             and type(elapsed) in (int, float) and 0 <= elapsed <= RETENTION_SECONDS),
                            default=0)
        seconds = min(ceiling, max(default, math.ceil(1.25 * max(p95, timeout_floor) + 10)))
        return {"timeout": seconds, "provider": provider, "model": model,
                "p95": round(p95, 1), "samples": count}

