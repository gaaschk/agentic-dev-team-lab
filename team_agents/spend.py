"""A per-run dollar limit, counted from the cost the router reports for each call.

The model-call budget counts calls; this counts money. Smart Router returns the
cost of a completed request in ``usage.cost``. Each run gets one meter. Before a
call starts, the meter refuses it once the run's known spend has reached the
limit; after a call succeeds, its reported cost is added. Calls that report no
cost are counted separately, never guessed.

The check happens before each call, so concurrent crew calls already in flight
can finish and take the total a little past the limit. Nothing here retries,
reroutes, or changes which model a stage uses.
"""
import math
import os
import threading
from contextvars import ContextVar
from functools import wraps

ENV = "LAB_RUN_SPEND_LIMIT_USD"
DEFAULT_LIMIT_USD = 10.0
SPEND_METER = ContextVar("run_spend_meter", default=None)


class SpendLimitReached(SystemExit):
    """The run's known model spend reached its limit; no more calls are started."""


def spend_limit(environ=None):
    """The configured limit in USD, or None when switched off with "off".

    Blank or unset uses the default. Anything else must be a positive number.
    """
    raw = (os.environ if environ is None else environ).get(ENV, "").strip()
    if not raw:
        return DEFAULT_LIMIT_USD
    if raw.lower() == "off":
        return None
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f'{ENV} must be a positive dollar amount or "off" (got {raw!r}).')
    return value


def _money(value):
    return f"${value:,.2f}"


class SpendMeter:
    def __init__(self, limit, *, spent=0.0, unknown=0, on_add=None):
        self.limit = limit
        self.spent = float(spent)
        self.unknown = int(unknown)
        self.on_add = on_add
        self._lock = threading.Lock()

    def check(self, stage="Model"):
        with self._lock:
            if self.limit is not None and self.spent >= self.limit:
                raise SpendLimitReached(
                    f"{stage}: spend limit reached ({_money(self.spent)} of {_money(self.limit)} known "
                    f"model spend for this run{self._unknown_note()}). No more calls were started. "
                    f"Raise {ENV} (or set it to \"off\") to continue.")

    def add(self, cost):
        """Count one completed call; cost is None when the router reported none."""
        with self._lock:
            if cost is None:
                self.unknown += 1
            else:
                self.spent += cost
        if self.on_add is not None:
            self.on_add(cost)

    def _unknown_note(self):
        if not self.unknown:
            return ""
        calls = "call" if self.unknown == 1 else "calls"
        return f"; {self.unknown} {calls} reported no cost"

    def summary(self):
        limit = "no limit" if self.limit is None else f"limit {_money(self.limit)}"
        return f"Known model spend this run: {_money(self.spent)} ({limit}{self._unknown_note()})."


def metered(ask, meter):
    """Wrap a model transport so every call it makes, in any thread, uses this meter."""
    if meter is None:
        return ask

    @wraps(ask)
    def call(*args, **kwargs):
        token = SPEND_METER.set(meter)
        try:
            return ask(*args, **kwargs)
        finally:
            SPEND_METER.reset(token)
    return call
