"""Operations agent: investigates runtime problems, decides how to recover,
and keeps its own persistent memory of what worked.

Recovery works at the single-call level: every model call is read-only, so
repeating one never repeats other work. Its workspace and tools come from
the shared Workbench (team_agents/workbench.py)."""

import json
import math
import os
import sys
import time
from collections import defaultdict, deque
from statistics import median
from urllib.request import Request, urlopen

from .agent_retry import LocalInferenceTimeout, RetryableAgentError, RunStopped
from .model_config import agent_model, resolve_model
from .profiles import job_profile
from .workbench import Workbench, home_for, step_format

# Run-wide hard stop: no retry path can reset these. The agent decides how
# many retries a failure is worth within them; they aren't a retry count.
RECOVERY_SECONDS = 1800  # failed-call time plus retry waits; LAB_OPERATIONS_RECOVERY_SECONDS
MAX_FAILURES = 100  # failed model calls plus failed stages (e.g. invalid output)
MEMORY_SHARE = 0.15  # most of either limit that optional memory steps may use
FALLBACK_ATTEMPTS = 3  # only when the operations model can't be consulted
STAGE_BACKOFF = (5, 120)  # first and longest stage-retry wait when operations can't help
SLOW_SECONDS = 60
HISTORY_LIMIT = 20
DEFAULT_TIMEOUT = 120
ADVISOR_DEFAULT_TIMEOUT = 60
ADVISOR_MIN_TIMEOUT = 45
ADVISOR_MAX_SECONDS = 120  # per consultation, including follow-up inference steps

TOOL_FORMAT = step_format("operations_step", {
    "action": {"type": "string", "enum": ["retry", "switch_route", "give_up", "keep"]},
    "route": {"type": "string"},
    "wait_seconds": {"type": "integer"},
    "timeout_seconds": {"type": "integer"},
    "reason": {"type": "string"},
})


def list_routes():
    """The router's offered routes, or [] if it can't be asked."""
    try:
        base = os.environ["SMART_ROUTER_URL"].rstrip("/").removesuffix("/v1")
        request = Request(base + "/v1/models",
                          headers={"Authorization": "Bearer " + os.environ["SMART_ROUTER_API_KEY"],
                                   "User-Agent": "agentic-dev-team-lab/0.1"})
        with urlopen(request, timeout=10) as response:
            return [m["id"] for m in json.load(response)["data"]]
    except Exception:
        return []


class Operations:
    def __init__(self, decide, *, advisor=None, routes=(), emit=None, sleep=time.sleep,
                 clock=time.monotonic, workspace=None, shell=None, autonomous=True,
                 keep_retrying=False):
        self.decide = decide
        self.advisor = advisor
        self.routes = list(routes)
        self.emit = emit or (lambda text: print(text, file=sys.stderr))
        self.sleep = sleep
        self.clock = clock
        self.bench = Workbench(workspace or home_for(job_profile("operations").role), shell=shell)
        self.workspace = self.bench.workspace
        self.autonomous = autonomous
        # Retry every failed stage until the run-wide limit: operations may
        # pick the route and wait, but can't end the run by giving up or failing.
        self.keep_retrying = keep_retrying
        self.unhelpful = 0  # consecutive stage failures operations couldn't help with
        self.stage_retries = 0
        self.stage_failures = 0
        self.recovery_seconds = 0.0
        self.memory_seconds = 0.0  # the part of recovery_seconds spent on memory steps
        self.recovery_limit = float(os.getenv("LAB_OPERATIONS_RECOVERY_SECONDS") or RECOVERY_SECONDS)
        self.history = []
        self._latency_samples = defaultdict(lambda: deque(maxlen=4))
        self._advisor_samples = defaultdict(lambda: deque(maxlen=HISTORY_LIMIT))
        self.reroute = {}  # failing route -> replacement, for the rest of the run

    def use_tool(self, step):
        return self.bench.use_tool(step)

    def _advisor_timeout(self, route):
        samples = self._advisor_samples[route]
        completed = sorted(seconds for seconds, timed_out in samples if not timed_out)
        estimate = ADVISOR_DEFAULT_TIMEOUT
        if len(completed) >= 5:
            p95 = completed[math.ceil(0.95 * len(completed)) - 1]
            estimate = math.ceil(1.25 * p95 + 5)
        # A local deadline that expired is only a lower bound, not a completion.
        last_bound = max((seconds for seconds, timed_out in samples if timed_out), default=0)
        return min(ADVISOR_MAX_SECONDS, max(ADVISOR_MIN_TIMEOUT, estimate,
                                           math.ceil(1.25 * last_bound + 5)))

    def think(self, situation):
        """Let the operations model investigate with its tools, then decide.
        None if it can't produce a usable decision."""
        if self.advisor is None:
            return None
        profile = job_profile("operations")
        role = profile.instructions()
        failures = sum(1 for h in self.history if h["outcome"] != "ok")
        context = {**situation, "history": self.history[-HISTORY_LIMIT:],
                   "run_totals": {"model_calls": len(self.history), "failed_calls": failures,
                                  "failed_stages": self.stage_failures,
                                  "max_failures": MAX_FAILURES,
                                  "stage_retries": self.stage_retries,
                                  "recovery_seconds_used": round(self.recovery_seconds, 1),
                                  "recovery_seconds_limit": self.recovery_limit,
                                  "memory_failed_calls": self.memory_failures(),
                                  "memory_max_failures": int(MAX_FAILURES * MEMORY_SHARE),
                                  "memory_recovery_seconds_used": round(self.memory_seconds, 1),
                                  "memory_recovery_seconds_limit": self.recovery_limit * MEMORY_SHARE},
                   "available_routes": self.routes}

        remaining = self.recovery_limit - self.recovery_seconds
        if situation.get("optional_step"):
            remaining = min(remaining, self.recovery_limit * MEMORY_SHARE - self.memory_seconds)
        deadline = self.clock() + min(ADVISOR_MAX_SECONDS, remaining)

        def ask(system, task, **kwargs):
            route = self.route_for(agent_model(profile, "LAB_OPERATIONS_MODEL"))
            started = self.clock()
            learned = self._advisor_timeout(route)
            timeout = min(learned, math.floor(deadline - started))
            if timeout < 1:
                raise RetryableAgentError("Operations consultation time budget reached.")
            try:
                result = self.advisor(system, task, stage="Operations", model=route,
                                      timeout=timeout, **kwargs)
            except LocalInferenceTimeout:
                if timeout == learned and self.clock() - started >= timeout:
                    self._advisor_samples[route].append((timeout, True))
                raise
            self._advisor_samples[route].append((self.clock() - started, False))
            return result

        try:
            step, _ = self.bench.loop(ask, role, context, fmt=TOOL_FORMAT, emit=self.emit,
                                      label="operations")
        except RunStopped:
            raise
        except (SystemExit, Exception) as exc:
            self.emit(f"[operations] Couldn't consult the operations model ({exc}); using the default policy.")
            return None
        if step is None:
            self.emit("[operations] Using the default policy.")
            return None
        return self._decision(step)

    def _decision(self, step):
        action = step["action"]
        if action == "switch_route" and step["route"] not in self.routes:
            self.emit(f"[operations] Ignoring switch to unknown route {step['route']!r}.")
            action = "retry"
        return {
            "action": action,
            "route": step["route"],
            "wait": max(0, min(int(step["wait_seconds"]), 120)),
            "timeout": max(15, min(int(step["timeout_seconds"]), 600)),
            "reason": step["reason"],
        }

    def switch(self, frm, to, reason):
        if to != frm:
            self.reroute[frm] = to
            self.emit(f"[operations] Switching {frm} -> {to} for the rest of this run: {reason}")

    def route_for(self, model):
        seen = set()
        while model in self.reroute and model not in seen:
            seen.add(model)
            model = self.reroute[model]
        return model

    def _observe_latency(self, stage, route, seconds):
        # Compare like calls within this run. A spike is diagnostic only; don't
        # call the advisor or retry an otherwise successful request for it.
        samples = self._latency_samples[stage, route]
        if len(samples) >= 3 and seconds >= 5:
            baseline = median(samples)
            if seconds >= 2 * baseline:
                self.emit(f"[operations] Latency spike: {stage} on {route} took "
                          f"{seconds:g}s vs. {baseline:g}s recent median.")
                return
        samples.append(seconds)

    # --- the wrapped model call --------------------------------------------

    def __call__(self, role, task, *, model=None, stage="Model", **kwargs):
        primary = model or resolve_model()
        timeout = kwargs.pop("timeout", None)
        optional = stage.endswith(" memory")
        longest = timeout  # an optional step may shorten its timeout, never extend it
        attempt = 0
        call_started = self.clock()
        while True:
            attempt += 1
            route = self.route_for(primary)
            started = self.clock()
            try:
                extra = {"timeout": timeout} if timeout else {}
                answer = self.decide(role, task, model=route, stage=stage, **kwargs, **extra)
            except RetryableAgentError as failure:
                # decide() raises retryable errors only for transport problems
                # (timeouts, 429/5xx, dropped connections): safe to repeat.
                seconds = round(self.clock() - started, 1)
                self.history.append({"stage": stage, "route": route, "seconds": seconds,
                                     "outcome": str(failure)})
                if not self.autonomous:
                    raise  # someone is watching: the human retry gate decides
                self.charge(seconds, optional)
                if self.exhausted(optional):
                    self.emit(f"[operations] {stage}: {'memory' if optional else 'run-wide'} "
                              f"recovery limit reached ({self.limit_text(optional)}); not retrying.")
                    raise
                decision = self.think({
                    "situation": "call_failed", "stage": stage, "route": route,
                    "optional_step": optional,
                    "error": str(failure), "seconds": seconds,
                    "timeout_used": timeout or DEFAULT_TIMEOUT,
                    "attempt": attempt,
                    "seconds_spent_on_this_call": round(self.clock() - call_started, 1),
                })
                if decision is None:
                    if attempt >= FALLBACK_ATTEMPTS:
                        self.emit(f"[operations] {stage}: giving up after {attempt} attempts "
                                  "(the operations model couldn't be consulted).")
                        raise
                    decision = {"action": "retry", "route": route, "wait": 2 ** attempt,
                                "timeout": timeout or DEFAULT_TIMEOUT, "reason": "default backoff"}
                if decision["action"] == "give_up":
                    self.emit(f"[operations] {stage}: giving up — {decision['reason']}")
                    raise
                if decision["action"] == "switch_route":
                    self.switch(route, decision["route"], decision["reason"])
                timeout = decision["timeout"]
                if optional:
                    timeout = min(timeout, longest or DEFAULT_TIMEOUT)
                self.emit(f"[operations] {stage} failed on {route}: {decision['reason']} "
                          f"Retrying on {self.route_for(primary)} in {decision['wait']}s "
                          f"(timeout {timeout}s, attempt {attempt + 1}).")
                self.charge(decision["wait"], optional)
                if self.exhausted(optional):
                    self.emit(f"[operations] {stage}: the {decision['wait']}s wait would reach the "
                              f"{'memory' if optional else 'run-wide'} recovery limit "
                              f"({self.limit_text(optional)}); not retrying.")
                    if optional:  # the run goes on: don't bill it for a wait never taken
                        self.charge(-decision["wait"], optional)
                    raise
                self.sleep(decision["wait"])
                continue
            seconds = round(self.clock() - started, 1)
            self.history.append({"stage": stage, "route": route, "seconds": seconds, "outcome": "ok"})
            self._observe_latency(stage, route, seconds)
            if attempt > 1:
                self.think({"situation": "recovered", "stage": stage, "route": route,
                            "seconds": seconds, "attempts": attempt,
                            "note": "Your recovery worked. Record what worked in your memory."})
            elif seconds >= SLOW_SECONDS:
                decision = self.think({"situation": "slow_success", "stage": stage, "route": route,
                                       "seconds": seconds})
                if decision and decision["action"] == "switch_route":
                    self.switch(route, decision["route"], decision["reason"])
            return answer

    def failures(self):
        failed_calls = sum(1 for h in self.history if h["outcome"] != "ok")
        return failed_calls + self.stage_failures

    def memory_failures(self):
        return sum(1 for h in self.history
                   if h["outcome"] != "ok" and h["stage"].endswith(" memory"))

    def charge(self, seconds, optional):
        self.recovery_seconds += seconds
        if optional:
            self.memory_seconds += seconds

    def exhausted(self, optional=False):
        """Memory steps also stop at their own smaller share, so they can't
        use up the recovery that the delivery stages need."""
        if optional and (self.memory_seconds >= self.recovery_limit * MEMORY_SHARE
                         or self.memory_failures() >= int(MAX_FAILURES * MEMORY_SHARE)):
            return True
        return self.recovery_seconds >= self.recovery_limit or self.failures() >= MAX_FAILURES

    def limit_text(self, optional=False):
        if optional:
            return (f"memory has used {self.memory_seconds:.0f}s of "
                    f"{self.recovery_limit * MEMORY_SHARE:.0f}s and {self.memory_failures()} of "
                    f"{int(MAX_FAILURES * MEMORY_SHARE)} failures; run total "
                    f"{self.limit_text()}")
        return (f"{self.recovery_seconds:.0f}s of {self.recovery_limit:.0f}s recovery time, "
                f"{self.failures()} of {MAX_FAILURES} failures")

    def stage_failed(self, recent_log):
        """Decide the stage-level retry gate in an autonomous run: 'r' or 's'.
        The agent decides how many stage retries are worth it; without a usable
        decision, or at the run-wide recovery limit, the run stops cleanly."""
        # A stage can fail with every model call succeeding (invalid output),
        # so stage failures count toward the run-wide limit too.
        self.stage_failures += 1
        if self.exhausted():
            self.emit(f"[operations] Stopping the run: run-wide recovery limit reached ({self.limit_text()}).")
            self.think({"situation": "gave_up", "recent_log": recent_log[-8:],
                        "note": "The run-wide recovery limit stopped this run. Record what was "
                                "tried and that it failed."})
            return "s"
        self.stage_retries += 1
        started = self.clock()
        decision = self.think({"situation": "stage_failed", "recent_log": recent_log[-8:],
                               "stage_retries_this_run": self.stage_retries - 1})
        if decision and decision["action"] == "switch_route":
            failing = next((h["route"] for h in reversed(self.history)), None)
            if failing:
                self.switch(failing, decision["route"], decision["reason"])
        if self.keep_retrying:
            return self._retry_stage(decision, self.clock() - started)
        if decision is None:
            self.emit("[operations] Stopping the run: the operations model couldn't be consulted.")
            return "s"
        if decision["action"] == "give_up":
            self.emit(f"[operations] Stopping the run: {decision['reason']}")
            return "s"
        self.emit(f"[operations] Retrying the stage: {decision['reason']}")
        return "r"

    def _retry_stage(self, decision, advice_seconds):
        """Wait as operations advised or, when it's unavailable or gives up, a
        doubling backoff; then retry. Only the run-wide limit stops the run.
        Advice and waiting both count toward that limit."""
        if decision and decision["action"] != "give_up":
            self.unhelpful = 0
            wait, reason = decision["wait"], decision["reason"]
        else:
            self.unhelpful += 1
            first, longest = STAGE_BACKOFF
            wait = min(first * 2 ** (self.unhelpful - 1), longest)
            reason = (f"operations gave up ({decision['reason']}), but this run keeps retrying"
                      if decision else "the operations model couldn't be consulted; backing off")
        self.charge(advice_seconds + wait, False)
        if self.exhausted():
            self.emit(f"[operations] Stopping the run: run-wide recovery limit reached "
                      f"({self.limit_text()}).")
            return "s"
        self.emit(f"[operations] Retrying the stage in {wait}s: {reason}")
        self.sleep(wait)
        return "r"
