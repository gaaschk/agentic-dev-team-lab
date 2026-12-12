# Spend, retries and recovery

[Back to the README](../README.md)

## Dollar limit per run

Every run has a spend limit, counted from the cost Smart Router reports for each
completed model call (`usage.cost`). The default is $10 per run. Set
`LAB_RUN_SPEND_LIMIT_USD` (in the environment or the private service config) to
another positive amount, or to `off` to only count. A bad value stops the
service at startup and the CLI before any call.

- Before each model call the run checks its known spend. Once it has reached
  the limit, the call is not started and the run stops with the amounts and the
  setting to change. It is never retried or rerouted.
- Calls already in flight finish, so concurrent crew calls can take the total a
  little past the limit.
- A call whose response carries no cost is counted separately and never
  guessed; the stop message and the end-of-run summary say how many there were.
- A recorded Feature Crews run keeps its spend in its checkpoint. Resume
  continues from that total, and Recover from saved work starts from the
  original run's total, like the model-call budget.
- The native runtime (CLI and web UI) is metered. The optional `openai`
  preview runtime uses the Agents SDK's own HTTP client and is not; `crewai`
  is only metered when CrewAI calls the transport on the CLI's own thread.

The run's activity log ends with the known spend when any call completed.

## Retry or stop

On a timeout, temporary router failure, or invalid agent response, choose
`r` to retry once, `a` to retry once automatically for this and later failures in
this run, or `s` (or Enter) to stop. A failed retry ends the run. This does not
override a real blocker or substitute for an approval.

In the web UI, an **Operations agent** (`team_agents/operations.py`, prompt in
`team_agents/roles/operations.md`, model via `LAB_OPERATIONS_MODEL`) handles runtime
problems by reasoning about them, not by following a fixed rule.
It also logs successful calls that take at least five seconds and twice the
recent median, after at least three successful calls on the same stage and
route. This alert alone does not retry the call, change the route, or consult
the Operations model.
The Operations advisor starts with a 60-second inference
timeout. After five successes on the same advisor route, it uses the 95th
percentile of recent successful calls plus 25% and five seconds of headroom,
bounded to 45–120 seconds. A full local timeout temporarily raises the next
deadline on that route; quick upstream errors do not. A consultation shares
one 120-second budget across its inference steps, clipped to any remaining
recovery allowance. Other agents' inference timeouts are unchanged.

**Interactive runs (Autonomous unchecked)** keep the behavior above, plus one
automatic retry per run for a genuine timeout on a stage marked
`auto_retryable` (`AgentRetry(auto_retries=1)`); anything else goes straight
to you. The CLI asks immediately (`auto_retries=0`). Operations never retries a failed call behind your back; it only
moves later calls to another route when a call is slow.

**Autonomous runs:** Operations is the only thing that decides retries, at
both levels, so there are no stacked retry budgets.

- When a model call fails (timeout, 429/5xx, dropped connection), the agent
  gets the error, the stage, how long the call ran, the timeout used, how
  many attempts and seconds this call has taken, totals for the run (model
  calls, failed calls, stage retries), recent call history (route, latency,
  outcome), and the router's real routes from `/v1/models`. It picks one
  action: `retry` (with a wait and timeout it chooses), `switch_route` (used
  for the rest of the run), or `give_up`. **It decides how many retries a
  failure is worth.** Each call is read-only, so repeating one never repeats
  other work.
- When a stage fails (for example, malformed output), it decides whether to
  retry the stage, retry it on another route, or stop the run, and it's asked
  again after each failed stage retry.
- When a call succeeds but takes 60s or more, it's asked whether to move
  later calls to another route before a timeout happens.

Before deciding, it can investigate with its workbench tools (see [the team's workspaces](team.md#every-agents-workspace-and-memory)), and
after a recovery works or it gives up, it records the outcome in its memory.

**Retry recoverable failures (web UI, on by default)**, separate from
autonomous approval: retries are decided as in an autonomous run, but a failed
stage (transport error or invalid answer) is always retried, alone and with its
failure as feedback. Operations still picks the route and wait; if it gives up,
times out, or answers unusably, the stage is retried after a doubling backoff
(5s up to 120s). Its advice time and the waits count toward the run-wide limit
below, which still ends the run. Rejections, blockers, and auth/config errors
still stop it at once. Uncheck the box for the behavior above. The CLI is
unchanged.

**Stop run** (web UI) is shown from start to finish. It wakes an open approval
or retry wait at once, and no model call, tool step, or output write starts
after it; a model call or command already running may finish first, but its
answer isn't used. Lessons aren't recorded for a stopped run. Outputs already
written stay; nothing is rolled back. A Stop names its run, so an old tab can't
stop a later run, and a new run can't start until the stopped one has finished.

Hard limits that stay in code:
- One run-wide hard stop that no retry path can reset: 30 minutes of
  recovery time (time spent in failed calls plus retry waits;
  `LAB_OPERATIONS_RECOVERY_SECONDS` to change it) or 100 failures (failed model calls plus failed stages, such as invalid output),
  whichever comes first. After that, nothing is retried and the run stops.
  Healthy work doesn't count toward it, and the agent sees how much it has
  used. It catches an agent stuck in a loop; it isn't a retry count.
- Only routes the router lists are accepted; waits and timeouts are clamped.
- If its own model can't be reached (30s timeout per step), a call gets at
  most 3 attempts with backoff, and a failed stage stops the run cleanly.
- Its own calls follow its route switches, so it stops using a route it
  found hung.

Every decision and its reason is logged with an `[operations]` prefix.
