# Agentic Dev Team Lab

This project is a reusable AI software team. It takes a product brief and
produces a release plan, technical design, independent QA plan, implementation
files, and code review. The reading-list app is an example, not part of the
team's runtime.

## Run the team

Run from the project root with Python 3.10 or newer. The live workflow uses
`SMART_ROUTER_URL` and `SMART_ROUTER_API_KEY` from the environment. Keep the key
out of the project.

```sh
python3 -B plan_release.py "Build a local CLI that saves short notes and lists them after restart."
```

Pass either a quoted prompt or one bundled example, not both:

```sh
python3 -B plan_release.py --example loan-submission
python3 -B plan_release.py --example reading-list
```

1. The **Product Lead** reads your brief and proposes release scope and acceptance criteria.
2. After you approve the plan, the **Architect** proposes a design. Approve it separately.
3. **QA Plan**: QA reads the approved scope, numbered acceptance criteria, and public
   interface, but not the implementation. It proposes at least one black-box
   check per criterion: setup, action, and observable expected result.
4. The **Implementer** gets the approved plan, design, and the QA plan, and proposes a
   structured list of files (path and content each), validated so every path is
   relative and can't escape the output location.
5. **QA Verify** (web UI only, see below): the host runs the QA plan's checks on
   the exact candidate.
6. The **Reviewer** reads the exact proposal and approved criteria and reports code blockers.

A QA plan is **not a test result**. The CLI and the `openai`/`crewai` runtimes
are previews: they never run model-proposed commands or code, so they have no
QA Verify step. In the web UI, QA Verify produces real pass/fail evidence under
the narrow limits described in [QA Verify](#qa-verify). The
[reading-list example](examples/reading_list/README.md) has its own sandboxed
runner and execution approval.

The baseline runner is linear, synchronous, and in memory. It doesn't save
checkpoints or resume after the process exits; only recorded feature-crew runs
in the web UI can resume (see Feature crews). No agent decides whether to
bypass an approval; whether the Implementer's proposed files are ever written
to disk is a human-configured, host-level decision (see Web UI below), not
something an agent or the generic runner does on its own. The CLI and the
`openai`/`crewai` runtimes never write the proposal to disk — it stays an
in-memory preview there.

## Web UI (v1, minimal)

`webapp.py` runs the same native workflow behind a single-page Flask UI:
type a goal, approve/reject the plan and design in the browser, and watch
each role's progress in a pipeline list on the left (click any finished
agent to see its full output; it auto-follows whichever stage is currently
running until you click one yourself, with a "follow run" checkbox to
re-enable that). A separate, collapsed "Activity log" holds the raw
tool-call/timing chatter. One run at a time, native runtime only.

Under the title, the page shows the commit the server started from (read
once from local Git at startup; hover for the full SHA), says so if tracked
files had local changes, and links to GitHub to compare that commit with
`main`. The server never checks GitHub itself, so the page doesn't claim it's
up to date; restart the server to pick up new code. Without Git it shows
"unknown".

```sh
./run.sh
```

`run.sh` creates `.venv` if it's missing, installs `requirements-web.txt`
(every run, so a dependency change or an incomplete venv self-heals), and
starts the server. Then open http://127.0.0.1:5050. `SMART_ROUTER_URL`/
`SMART_ROUTER_API_KEY` still have to be set in the environment, same as
the CLI.

For a Mac mini that runs independently of your laptop, see
[the boot-time service setup](docs/mac-mini-service.md). It uses private router
configuration, runs as your ordinary user, and keeps the UI on loopback.
When Smart Router runs on the same Mac, use its authenticated loopback URL
(e.g. http://127.0.0.1:8001) in the private service configuration instead of
routing long model requests through a public gateway. Verify the local endpoint
accepts the same Router key before switching; restart only this service.
Feature Crews retries a transport timeout once within the existing run budget.
A longer local timeout cannot extend a gateway's own deadline.

The workspace starts with a project brief and a Start project action. Autonomous
mode skips optional project approval prompts; host checks still run. Expand
advanced settings for the workflow, recovery preference, and optional intermediate
output folder. Completed candidate downloads and their QA evidence remain in
Previous projects. Intermediate stage documents need an output folder. Run
progress, review requests, and results appear in the workspace below the brief;
the activity log and build details are available without crowding the main form.

`run.sh` also tees the server's output to `webapp.log` in the project root
(git-ignored), in addition to the terminal, so activity can be inspected
after the fact or from a session that isn't attached to that terminal —
`tail -f webapp.log`.

### Writing outputs to disk

The page shows each stage as a readable document (headings and lists), with
proposed files as code blocks.

The start form has an optional "Write outputs to" field. Leave it blank and
no stage documents or implementation files are kept. Set it
(e.g. `./runs`) and each run gets its own timestamped subdirectory containing,
for every stage that finishes: a `.md` file (a generic, readable rendering of
that stage's JSON output — headings per field, bullet lists for arrays, code
blocks for proposed files) and,
for structured stages, the raw `.json` alongside it. **This is the one place
in the lab that writes the Implementer's proposal to disk as real files**:
first under `<run>/draft/` (revisions go to `draft-2/`, etc.), and again under
`<run>/implementation/` only after all checks and approval gates pass on the
final candidate. Anything only in a draft directory is not approved. Every proposed path is validated twice (once
when the Implementer's response is parsed, once again right before the write)
to be relative and unable to escape that directory, and a path that fails
either check is skipped with a logged reason instead of written anywhere.

### Previous projects and revisions

When automatic retries are on and a quality review or QA Verify requests changes, the
Implementer gets the rejected draft and the findings (for QA Verify, the real
process results). It revises, and the revised candidate goes through fresh
checks. Earlier approved planning is kept. Approval rejections, policy blocks,
and a QA Verify `NOT_RUN` still stop the run.

### QA Verify

Every web UI run verifies the candidate right after the Implementer, before
any review, and nothing is published unless it passes. The agent in the
`qa_plan` seat does it; there is no extra seat to staff. The pipeline shows
the two stages as `<agent> — QA Plan` and `<agent> — QA Verify`.

Before any of that, three host checks stop work that could never pass:

- **Runtime preflight.** A web run isn't started if QA Verify can't run on
  this host (`LAB_AGENT_SHELL=0`, no macOS sandbox, or `python3` unable to
  start inside it).
- **Feasibility, before the Implementer.** In the same QA Plan call, the QA
  agent classifies every planned check as `host_runnable`,
  `unsupported_runtime` (needs a browser, network, database server, installed
  package, or other service), or `manual_evidence` (needs a person's
  judgment, clickthrough, or sign-off), with a reason for anything not
  runnable. If any check isn't `host_runnable`, the run stops before the
  Implementer and lists each blocked check and why. Checks aren't dropped,
  weakened, turned into optional notes, or retried unchanged. You change the
  approved plan, or run it where those checks are supported. The CLI preview
  (`plan_release.py`) doesn't classify, so its QA plan is unchanged.
- **Runnable source, before QA Verify.** A handoff with no non-empty `.py`
  file (configuration only, for example), or with a `.py` file that doesn't
  parse, is incomplete. It never reaches QA Verify. The host parses the
  Python without running it. The Implementer step fails as a recoverable
  error under the run's usual retry policy, and the retry gets the exact
  reason as `prior_failure` along with the original request.

1. The QA agent maps every planned check, by its index, to Python command-line
   runs of the candidate: a relative `.py` entrypoint from the candidate,
   arguments, optional stdin, the expected exit code, and one or more stdout
   assertions (`equals`, `contains`, `not_contains`). It sees the approved
   criteria and interface, the QA plan, and the candidate's file names, not
   its contents. It can't change the checks. A check that can't be expressed
   this way is marked unsupported, with a reason.
2. The host runs each mapped check's invocations in order in a fresh,
   disposable copy of the exact in-memory candidate, so state carries over
   within a check but never between checks. Each invocation runs as
   `python3 <entrypoint> <args>`, with no shell, in the macOS sandbox with **no
   network**. It can read the system's tools and nothing else outside its copy:
   not the shared workspace, your home folder, other project files, or local
   services. It gets 10s per process, and any file it writes, stdout included,
   is capped at 256 KB. The real exit codes and output decide the result.
3. The result lists each check with its status and the real exit code,
   stdout, and stderr:
   - `PASS`: every check ran and passed.
   - `CHANGES_REQUIRED`: a check really failed (wrong exit code, missing
     output, or a timeout). This goes to the Implementer through the revision
     loop above, within the run's usual limits.
   - `NOT_RUN`: something couldn't run. The causes are a check marked
     unsupported, `LAB_AGENT_SHELL=0`, no sandbox (for example off macOS),
     `python3` unable to start inside it, or the copy couldn't be made.
     `NOT_RUN` is never a pass. No revision can fix it, so the run stops with
     nothing published.

**Scope.** Supported: projects whose every approved check is visible from a
Python CLI using only the standard library, on macOS with the offline sandbox.
Not supported: web or browser UIs, HTTP APIs, database servers, installed
dependencies, other services, and acceptance that needs a person's evidence.
Plans that need those are blocked before implementation, as above. A check
that still turns out unrunnable at QA Verify is reported `NOT_RUN`, never faked. `LAB_AGENT_SHELL=host` doesn't widen this: QA Verify never runs
outside the sandbox. The mapping is a model's translation of the approved
checks. The reviewer and the shown results let a person judge it, but the host
can't prove that a mapping fully captures a check.

**Previous projects** lists work started in the web UI after this feature
was added. **Run again** starts a fresh run with the same brief and run options.
It does not resume an old worker, copy approvals, or overwrite its output.
**Resume** continues an eligible failed or interrupted Feature Crews run under
the same run ID (see Feature crews).
History is stored locally in the git-ignored `.agents/project_history.sqlite3`.
Avoid putting credentials in project briefs.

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

Before deciding, it can investigate with its workbench tools (see below), and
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

### The Project Manager builds the team

In the web UI, each run starts with the Project Manager. It sees the whole
roster and assigns an agent to each release job (`plan`, `design`, `qa_plan`,
`implement`, `review`). It also compares delivery patterns from a versioned
catalog (`team_agents/sdlc_catalog.py`) against the brief. It gives each one a
decision (use, reject, defer) and a reason, then composes extra **steps** from
the used patterns' recipes. Before you approve that team (autonomous runs
approve it automatically), its panel shows the exact run order, starting with
the Project Manager step and the team approval you're being asked for. Each row
says why it's there: bootstrapped controller, staff assignment, composed step,
composed gate, approval gate, or policy check. Composed rows also carry their
pattern and task. Those same steps then run. The saved team-plan document keeps
the Project Manager's plan as returned, without this order.

**Patterns.** Each entry has fit, poor fit, tradeoffs, the evidence it needs,
source links, and what this lab can actually do with it. The sources are
background only; they don't authorize any action.

| Pattern | Support here | What runs |
|---|---|---|
| `spec_anchored_change` | partial | Baseline spec and scoped change supplied in the brief; the [reading-list pilot](examples/reading_list/README.md#asdlc-pilot-evolve-a-verified-baseline) independently checks continuity |
| `direct_delivery` | executable | The jobs alone, plus optional advice |
| `test_first_fix` | executable with a host checker | A check that must fail on the baseline, implement revising against the checker's real failures, and a retest |
| `discovery_prototype` | executable | Advice, then a throwaway prototype that a person accepts at a gate before the plan job |
| `independent_review` | executable, sequential | Extra reviewers of the final exact proposal, one after another (not concurrent); each must PASS to publish |
| `thin_slices` | partial | One slice per run; the next slice is a new run |
| `rehearsed_migration` | partial | A rehearsal plan only: a host check on synthetic data when one exists, then a person's gate. It never touches real data and never rolls out |
| `incident_to_intent` | partial | Advice that restates an incident from the brief as criteria for the plan |
| `canary_rollout` | knowledge only | Nothing; it can only be rejected or deferred |

Sources: [Anthropic artifact gates](https://assets.claude.com/5f640b0ae71b855ddd9989d43952da707f62866f.pdf),
[Building effective agents](https://www.anthropic.com/research/building-effective-agents),
[Scrum Guide](https://scrumguides.org/scrum-guide.html),
[Canarying releases](https://sre.google/workbook/canarying-releases/),
[Design Sprint](https://designsprintkit.withgoogle.com/methodology/overview),
[Test-Driven Development: By Example](https://www.pearson.com/en-us/subject-catalog/p/test-driven-development-by-example/P200000009421/9780321146533).

**Steps.** There are five registered step types, and the host refuses anything else:

- `advise`: a report.
- `prototype`: a file preview that is never run or published.
- `gate`: a person accepts one artifact.
- `review`: an extra review of the final proposal.
- `check`: the run's host checker.

Each step names its inputs: `goal`, approved artifacts, `qa_plan`, `proposal`,
`review`, or an earlier step. It runs as soon as they exist; ties keep the job
order, then the Project Manager's order. An `advise` or `gate` step can feed
its output to the plan, design, or implement job as advice, but only if its
inputs exist before that job. The host refuses a plan, and the Project
Manager's stage fails through the usual retry prompt, when:

- the comparison is missing, or a reason just repeats the catalog;
- it selects a knowledge-only pattern;
- a step is of an unknown type, has unknown or later inputs, or feeds a job it would have to wait for;
- an agent appears twice, or sits outside its `## Crew Phase`;
- a gate or check names an agent;
- a gate reads `review` or anything after it. Publication follows the last
  passing check, right after review, so a later gate couldn't hold anything back;
- a prototype reads anything beyond the brief and earlier pre-plan steps, or
  lacks a gate that reads it and feeds the plan job;
- a used pattern lacks its evidence, for example a test-first fix without a failing baseline check;
- the plan exceeds a limit: 8 steps, 4 inputs per step, a check budget of 3, or the text lengths;
- the assembled run fails the runner's own handoff check.

**Gates the Project Manager adds** ask a person in interactive runs (and in the
CLI); rejecting one stops the run. In an autonomous web run they are accepted
without asking, like the team, plan, and design approvals. Checks, QA, reviews,
and security limits still apply.

**Checkers.** A checker is host code supplied to a run (`ManagedRelease(checker=...)`), never
named or written by a model. It reads the proposal's declarative files (JSON)
and computes its result in host code. **A checker never executes proposed code,
shell commands, or migrations.** (QA Verify, above, is separate.) When a run has a checker:

1. Implement gets the checker's real failures and revises, up to the plan's budget.
2. That budget counts every attempt in the run, so a retry or re-entry doesn't reset it.
3. A retest of the final exact proposal must PASS before anything is published.
4. When the budget is exhausted, the run stops before review and nothing is published.

Web UI runs have no checker yet, so the Project Manager has to defer check-based
patterns there. The offline fixtures in `examples/sdlc_fixtures.py` cover
three synthetic briefs: a shipping-fee bug, an ambiguous saved-carts feature,
and a customer-field migration. Two of them have host checkers.
`tests/test_composed_sdlc.py` drives all three through the same Project Manager entry point with scripted
answers. That proves what the host builds and runs, not how a live model
chooses.

- Advice from `advise` steps never changes approved scope. With the same inputs, a step
  placed in PR #13's discovery, assurance, or readiness phase still runs in the
  same position.

The jobs, their contracts, and their approvals are the same in every run;
only who does them changes. Any roster agent can fill a job, including the
Project Manager's own profile. Each agent holds one seat per run, and the agent
that implements can't review. Selecting any agent whose Markdown has `## Policy` with
`- defensive_security_review` (the Chief Security Officer does) adds a
**Security Review** of the proposed code after the Reviewer. A selected marked
agent that didn't implement runs it; if the only marked agent is the
implementer, the independently assigned reviewer runs it instead, so no agent
reviews its own code; any agent may still implement. `CHANGES_REQUIRED` in the
Security Review ends the run as failed. Code is published only after every check passes. The
command-line release (`plan_release.py`) runs each job's default agent.

To add an agent, create a snake_case Markdown file in `team_agents/roles/`
with a heading and instructions; nothing needs registering. `## Goal` is what
the Project Manager reads, and `## Crew Phase` (`discovery`, `assurance`, or
`readiness`) limits which composed steps it can take, by what they read: only
the brief (discovery), the approved plan or design or the QA plan (assurance),
or the proposal (readiness). `## Default For`
lists the jobs it does when nobody else is chosen; each job, plus the
`team_plan` and `operations` controllers, needs exactly one default. To run one
on its own:

The first heading is the role title. An optional `## Name` section gives the agent a display name.
The web Run Timeline shows the assigned agent’s name and role (or just the role when unnamed).
Host-executed tasks are labeled Orchestrator, not attributed to a roster agent.

```bash
.venv/bin/python -m team_agents --list
```

```bash
.venv/bin/python -m team_agents --artifact README.md devex_lead "Find onboarding friction."
```

### Every agent's workspace and memory

In the web UI, every agent (each job's agent, the Project Manager, each
phase assignment, and Operations) has its own persistent workspace under `.agents/`
(git-ignored; `LAB_AGENTS_HOME` to move it), for example
`.agents/architect/`. Inside it, the agent can list, read, and write files,
and it keeps its own memory of what it tried and what worked. It decides the
format and structure itself. The shared code is `team_agents/workbench.py` and
`team_agents/sandbox.py`.

- **Before answering**, each agent checks its memory and can use its tools,
  up to 4 steps (8 with `LAB_AGENT_MEMORY=full`). Its notes are added to its task. This happens once per stage
  per run, not again on a retry. With the shell off, an agent with nothing in
  either workspace skips this step.
- **Once proposed code exists**, each agent that answers after it (Reviewer,
  security review, readiness assignments) must run at least one command on a
  copy of it before answering, when the shell is on. The real output goes into
  its task. An agent that advised earlier prepares again.
- **When a run doesn't complete** (it failed, was rejected or stopped), each
  agent that ran is shown how the run went: each stage's status and output,
  approvals, the Reviewer's verdict, and recent log. It must save lessons to its
  memory before it can finish this step (still within the step limit). After a
  completed run this step is skipped unless `LAB_AGENT_MEMORY=full`.
- Memory steps go through the operations agent like any other call, marked
  as optional steps (90s timeout, which a retry can shorten but not extend),
  so a hung route gets rerouted rather than losing memory. All memory steps in
  a run together get 15% of each hard limit above (270s of recovery time or 15
  failed calls by default), leaving the rest for the stages. If recovery gives
  up on one, the agent answers without it and memory is off for the rest of
  that run.

**How much memory costs.** `LAB_AGENT_MEMORY` sets how many model calls the
memory loops may use. Every memory step is a model call.

- `lean` (default): agents read memory before answering, record lessons only
  after a run that didn't complete, and each loop stops after 4 steps.
- `full`: the earlier behavior, with lessons after every run and 8 steps a loop.
- `off`: no memory reads and no lessons.

In every mode, an agent that answers after proposed code exists still runs it
first when the shell is on, because that is review evidence rather than memory.
A completed run is mostly a confirmation, so `lean` stops paying a lesson loop
per agent for it while keeping the lessons from failures, where they change
what the agent does next.

**A shared workspace per run.** Paths starting with `run/` are in a folder the
whole team can list, search, read, and write: `<run>/workspace/` when you set an
output folder, otherwise a temporary folder removed after the run. The
Implementer's proposed files are copied to `run/proposal/` so others can read
and run them. Publishing never reads from this folder.

**Shell commands run in the macOS sandbox** (60s limit each, every command and
its output logged). A command can:

- read and write only the agent's own workspace and the run's shared one, plus
  read the system and developer tools it needs to run;
- use the internet, but not services listening on this machine (so it can't
  reach the web UI);
- see none of your environment variables, keychain, or home folder.

It can still reach other machines on your network, and anything an agent can
read, it can also send over the internet. Agents are told not to, and a prompt
is not a boundary. `sandbox-exec` is deprecated by Apple, though it still ships.

`LAB_AGENT_SHELL=0` turns the shell off. Where the sandbox isn't available
(for example off macOS), the shell is off. `LAB_AGENT_SHELL=host` explicitly
opts in to an **unsandboxed** shell with your full access to files and network;
only variables ending in `_KEY`, `_TOKEN`, `_SECRET`, or `_PASSWORD` are held
back from it. Both settings also govern QA Verify: `0` stops web runs from
starting (the runtime preflight), and `host` does not apply to it. It always
uses the offline sandbox.

Each agent's title must be unique, since it names the agent's stage and memory.

Before starting any web UI run, the operations agent also checks the
environment: `SMART_ROUTER_URL`/`SMART_ROUTER_API_KEY` are set and the router
is reachable. If not, it refuses to start, with a clear message, instead of
crashing mid-run.

The lab sends `X-Smart-Router-Memory: off` and requires acknowledgment. This
disables GBrain retrieval and save-back for these requests, not usage logging.
Each call prints elapsed time and an ID you can find in the router's
`[request_trace]` logs.

## Layout

- `plan_release.py`: CLI and router adapter.
- `workflows/release.py`: declares the team order, named handoffs, and approval gates.
- `workflows/runner.py`: runs those steps and enforces approvals and retry limits.
- `team_agents/`: one Python module per role (`product_lead_agent.py`,
  `architect_agent.py`, `qa_agent.py`, `implementer_agent.py`, and
  `reviewer_agent.py`), plus shared helpers and Markdown prompts under `roles/`.
- `examples/reading_list/`: sample contract, Reviewer fixtures, one bounded
  Implementer exercise, and deterministic reading-list QA.
- [`examples/loan_submission/`](examples/loan_submission/README.md): fictional state transitions and duplicate-submission checks.
- `tests/`: regression tests for the lab and examples. Run
  `python3 -B -m unittest discover -s tests -q` from the project root.

Set `DEFAULT_MODEL` to choose the route for every role, for example:

```sh
DEFAULT_MODEL=smart-auto python3 -B plan_release.py "Build a local notes CLI."
```

An agent's own setting wins (`LAB_<AGENT_ID>_MODEL`, for example
`LAB_CSO_MODEL`), then the job's: `LAB_PRODUCT_MODEL`, `LAB_ARCHITECT_MODEL`,
`LAB_QA_MODEL`, `LAB_IMPLEMENTER_MODEL`, or `LAB_REVIEW_MODEL`. If none is
set, the role uses `smart-auto`. Empty values count as unset. This also
applies to the standalone reading-list Implementer and Reviewer exercises.

**Cheaper routes for small roles.** `config/role_models.json` gives four small,
structured jobs their own default route, ahead of `DEFAULT_MODEL` but behind any
`LAB_*_MODEL` setting:

| Key | What it covers | Override |
|---|---|---|
| `operations` | the Operations advisor's recovery decisions | `LAB_OPERATIONS_MODEL` |
| `decision_adviser` | Ask adviser drafts in the Inbox | `LAB_DECISION_ADVISER_MODEL` |
| `question_review` | the product-side check of proposed Inbox questions in Feature Crews | `LAB_QUESTION_REVIEW_MODEL` |
| `memory` | every agent's memory preparation and lesson steps | `LAB_MEMORY_MODEL` |

All four ship as `smart-flash`. Smart Router reads `smart-<name>` as a pin to
models whose ID contains that name, then still picks the cheapest one that
clears the prompt's bar, so these jobs stay on Flash-class models instead of
escalating to frontier ones. If the router's catalog has no eligible match it
answers HTTP 422, and the transport retries that call once on the route the job
would otherwise use. A route you set yourself is never swapped. Set
`LAB_ROLE_MODELS=off` to ignore the file, or set one variable (for example
`LAB_OPERATIONS_MODEL=smart-auto`) to move one job back.

The original scripted loan exercise is archived separately at
`../agentic-dev-team-lab-archive/scripted-loan`.

## Choose a workflow runtime

The native runtime remains the default and has no third-party dependencies.
`--workflow-runtime openai` runs all five roles with the OpenAI Agents SDK and
includes QA planning automatically. The host still enforces both approval
gates, artifact validation, and bounded retries. This runtime only holds the
Implementer's proposal in memory; it never writes or runs it (only the web
UI's optional output location does that). SDK trace export is disabled; model
requests go to your configured Smart AI Router.

Install the optional SDK in a virtual environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-openai.txt
```

Run the whole preview-only workflow with `smart-auto`:

```sh
DEFAULT_MODEL=smart-auto .venv/bin/python -B plan_release.py --workflow-runtime openai --example loan-submission
```

On the Mac with the router project's SDK already installed, you can use
`~/ProjectHome/smart-ai-router/.venv/bin/python` instead. Set
`SMART_ROUTER_URL` and `SMART_ROUTER_API_KEY` as usual. Unset any
`LAB_*_MODEL` role overrides if you want all five roles to use the same route.

To compare just the Reviewer backends, run the separate fixture command:

```sh
LAB_REVIEW_MODEL=smart-sonnet .venv/bin/python -B -m examples.reading_list.review_fixtures --runtime both
```

The runtime registry is in `runtimes/workflow.py`; all runtimes consume the
shared workflow definition in `workflows/release.py`. The SDK Reviewer can
only read the approved criteria and candidate in memory, not execute anything.

### CrewAI

The CrewAI runtime uses a `Flow` to sequence the same workflow definition and
one bounded, read-only Crew task for each role. The shared host gate still
requires explicit plan and design approvals. CrewAI uses the lab's existing
router transport, including the memory opt-out and request ID checks. It
doesn't execute the generated preview or export traces.

CrewAI and the pinned OpenAI Agents SDK require incompatible versions of the
`openai` package, so install CrewAI in a **separate** environment (Python 3.12
was used for testing):

```sh
python3.12 -m venv .venv-crewai
.venv-crewai/bin/python -m pip install -r requirements-crewai.txt
.venv-crewai/bin/python -B plan_release.py --workflow-runtime crewai --example reading-list
```

To compare Reviewer outcomes with identical fixtures and the same router
model pool, run each from its own environment:

```sh
LAB_REVIEW_MODEL=smart-sonnet .venv-crewai/bin/python -B -m examples.reading_list.review_fixtures --runtime crewai
LAB_REVIEW_MODEL=smart-sonnet .venv/bin/python -B -m examples.reading_list.review_fixtures --runtime openai
```

Add `--loan-regression` to either command to test the draft that was incorrectly
treated as an already-submitted application.

## Feature crews

New browser projects use Feature Crews automatically. Choose a sample or
write your own brief in the project composer. Existing run history and
sequential CLI workflows are unchanged.

```sh
python3 -B plan_release.py --feature-crews "Create a fictional loan application with draft, submission, and status lookup."
```

By default the product lead proposes epics, features, acceptance criteria, and
dependencies. If you already have the feature list, put it directly in the CLI
brief or Feature Crews web prompt using this Markdown section:

~~~markdown
## Backlog and crew boundaries
1. draft: Save an application and reopen it by ID after a restart.
2. submit: Submit an existing draft once; replaying the request does not create another submission.
   Depends on: draft
~~~

Use one numbered line per feature (up to six), a unique snake_case ID, and an
observable requirement. An optional indented Depends on line lists comma-separated
feature IDs; omit it when there is no required execution order. The runner validates
the supplied backlog and skips the model planning call. This does not add independent
QA or bypass approval.

After approval, the PM staffs each feature from the Markdown
roster. Separate crews design in parallel. Critics see the other designs and
send concrete questions directly to the owning crews. Each lead must respond
to every finding before any build preview. If a crew needs a peer to change its
interface, it sends a targeted request. The owner revises, then the requester
checks the revision. Follow-ups continue while the crews reach a new low in
open requests and blockers. Two rounds without a new low trigger PM escalation,
even if agents rewrite their plans. The run can still be stopped by the user.
If crews report incompatible designs, the PM proposes one shared contract
and every crew gets one round to adopt it. Remaining blockers stop the run.
Review the full exchange and revised designs at the second gate.

Builders see all revised interfaces. Independent features get up to three
concurrent builder calls; dependent features receive the proposals of their
declared prerequisites. Conflicting file paths stop integration rather than
silently overwriting another crew's work. By default this is an in-memory
preview: no shell, execution, output files, or Git operations. The sequential workflow is unchanged; a feature-crew preview without checks is not a QA pass.

### Optional offline integration QA

Add `--integration-checks <path.json>` to the feature-crew command or open
**Advanced settings → Independent integration checks** when
starting a custom brief in the web UI. Supply a trusted, host-authored JSON
array of checks (web upload: up to 256 KiB). The web app saves the same suite
with the run for Resume and Run again. Samples with bundled checks use them
automatically. The form includes a downloadable example for the fictional loan CLI.
Without a suite, the web result is explicitly a draft, never a verified download. Each check has a unique `name`,
one or more feature IDs in `owners`, and an ordered array of `invocations`.
An invocation has `entrypoint` (a relative candidate Python file), `args`,
`stdin`, `expected_exit`, and `stdout` assertions such as
`{"match":"equals","text":"draft"}`. The Product Lead gets the required owner
IDs, not the assertions. Use a brief that describes the intended public CLI.

The verifier runs the combined candidate on macOS, with no shell or network,
in a fresh copy per check. If a check fails, only its named crews get the
observed failure and one opportunity to revise their own files. The host
then reruns the entire suite. The evidence records fingerprints of both the
combined files and the check suite. There is no host-shell fallback, publication
or deployment; without the sandbox, the result is `NOT_RUN`. The optional
flag exits nonzero for `NOT_RUN` or a failed final suite.

### Try the feature crews on a fictional loan application

```sh
DEFAULT_MODEL=smart-auto python3 -B plan_release.py --feature-crews --example loan-crew-pilot
```

This opt-in pilot supplies both the brief and its host-owned integration
checks. The brief gives the crews a shared CLI contract. Draft owns storage,
Submit and Status build against it in parallel, and CLI joins the features.
The offline checks exercise persistence, repeated submission, isolation
between applications, and unknown IDs. There is no real lending or external
service. Answer the two approval prompts to continue; any final status other
than `PASS` exits nonzero after a candidate has been built.

The model sees the brief and required feature IDs, not the check invocations
before its initial build. Look at the reported collaboration and evidence to
see what happened; a green check proves the tested CLI behavior, not every
possible loan scenario. The previous `loan-submission` example is unchanged.

### Feature crews in the web UI

The workspace navigation separates **New project**, **Current run**, **Inbox**,
**History**, and **Activity**. Open **Workboard** from the current run to see
crew requests without scrolling past the timeline. Switching views keeps your
selected task and unsent text in the open browser tab. The inbox badge shows
pending decisions, and live approval prompts remain available on every view.

Choose **Workflow → Feature crews**, then pick **Custom brief** or a bundled
example. The project backlog, crew assignments, dependency waves, direct
challenges, replies, and build previews appear in the run sidebar. Select a
stage to inspect its artifact. The loan crew pilot also shows the real integration
QA results and any repair round. With a custom brief, the UI explicitly
reports that integration QA did not run. Once there is a combined candidate,
**Download project** exports a ZIP after a QA pass. **Download draft** exports
an unverified candidate if QA did not run or did not pass. The archive includes
the exact files under `project/` and the verdict in `QA-STATUS.txt`. No server
output folder is needed. Recorded candidates and their verification evidence
are retained beside local project history, outside agent workspaces. Downloads
remain available from **Previous projects** after another run or server restart.
The archive includes the candidate digest and verification evidence; a digest
identifies the exact file paths and contents checked, not production readiness.

The normal sequential release still defaults to its existing behavior. Feature
crews use the same approval and Stop controls. To retry a failed feature-crew
run, choose **Run again** under **Previous projects**; the mode and example are kept.
Run again starts a new linked run; it does not resume a checkpoint.

**Decision inbox** is for unresolved choices about the product. The project
manager resolves crew coordination and implementation gaps using the brief and
prior decisions. A product-side reviewer checks proposed questions before they
can reach the inbox and returns technical or already answered choices to the
team. Existing permission and approval gates stay separate. The inbox shows the
question, affected crews, and where to answer.
Crews whose designs and dependencies are ready keep building. If the remaining
work needs your answer, the run shows **Waiting for your decision**, not Failed.
The answer and checkpoint survive a server restart. Sending the answer continues
the same run once the server is idle; if a different run is active, use
**Continue with saved decision** afterwards. Work whose exact inputs still match
is reused. No partial candidate is published, and approval gates and validation
still apply. Use **Stop project** in the inbox to end a parked run.

Use **Ask adviser** on an open question for a draft based on the saved brief,
prior decisions, and the reported blockers. A malformed draft gets at most one
automatic correction attempt.
The adviser distinguishes routine choices, owner preferences, and requests to
expand authority. The reason and any decision that genuinely needs you stay
separate. **Use draft** copies only the paste-ready instructions into an editable
reply. Only **Send decision** answers the question and can continue the run.
The role is configured in `team_agents/roles/decision_adviser.md`; set
`LAB_DECISION_ADVISER_MODEL` to override its model.

**Resume** is separate. A recorded Feature Crews run can continue under the same
run ID after a failure or server interruption if it has saved replies, remaining
model-call budget, and no retained final candidate. The host keeps a private, versioned SQLite checkpoint beside project
history (`.agents/run_checkpoints.sqlite3`, git-ignored). It holds only validated
stage replies and completed approvals, each keyed by run ID, stage, and the exact
input or artifact digest:

Use **Resume with decision** to supply a shared implementation decision to a
previously failed or interrupted run that has no open inbox question. It applies to reconciliation for that attempt, without editing the
original brief, skipping checks, or invalidating earlier work. If you need to
resume again, supply the same decision to reuse matching downstream replies.
Use a new run for changes to the brief itself.
- A completed reply is reused only for the identical stage input. Anything
  unfinished, any step whose input changed, or any old reply that fails current
  validation calls the model again.
- An approval is reused only for exactly the same artifact. A rejection or an
  unanswered prompt is never saved, so it cannot be bypassed.
- Integration QA is never saved: it always runs fresh on the exact combined
  candidate, and only that evidence is retained with the download.
- Each model call reserves budget (200 per run) in a committed transaction before
  it starts, so calls a crash left unfinished still count after a resume.
- A per-run operating-system lock lets only one server process run or resume a
  run; the OS releases it if that process dies. Stopped, rejected, and completed
  runs are final. Resume does not reset the budget or recover a corrupt checkpoint.
  Use Run again if Resume is unavailable.

The **Workboard** under the run shows each cross-crew request and failed check:
requester, owner, the owner's design or file revision, and its lifecycle (open,
revised by the owner, then verified by the requester or by fresh host QA).
After a failed integration check, a crew whose fix needs another crew's file
sends that owner a request instead of editing it; the owner answers with a
revision of its own files, and the requester rechecks it before QA reruns.
Answers, reworded or regrouped requests do not count as progress; only a
requester-verified owner revision does.

### Releasing durable downloads

Before rollout, use a separate staging checkout and history location. Complete a
recorded run, download its ZIP, restart the staging server, and download the same
run from Previous projects. Start a second run and confirm the first remains
available. Inspect the archived verification evidence: required unsupported or
failed checks must never appear as a pass. Exercise Stop and a repaired candidate
to confirm an earlier revision's evidence cannot verify later files.

Run `python3 -B -m unittest discover -s tests` with Flask installed. Tests needing
the offline macOS sandbox or optional runtime packages may skip; inspect those
skips before claiming coverage. GitHub Actions runs the same suite on macOS for
every pull request and push to `main` (`.github/workflows/tests.yml`), and lists
what it skipped. It makes no model calls. No live model, staging, or deployment check is
implied by unit test success.

Back up local project history and retained candidate records together before
release. Monitor retention failures, unavailable downloads, digest mismatches,
and storage growth. Records are retained until the operator removes them; there
is no automatic expiry in this slice. For rollback, return to the previous code
revision and preserve the records. Old code ignores the additional files; its
current-run-only download behavior returns. This change adds no deployment
authority and makes no claim about browser QA, service health, or tenant isolation.

### Queue an explicitly labeled GitHub issue

The GitHub connector is off by default. To enable it on an operator-controlled
deployment, configure one public repository with `LAB_GITHUB_TASK_REPOSITORY`
(owner/repo) and set `LAB_GITHUB_WEBHOOK_SECRET` in the private service config.
Use the same high-entropy secret in GitHub and subscribe to Issues with a JSON
body. Deliver only to the intended `/connectors/github/webhook` endpoint using
HTTPS. The opt-in label defaults to `agentic-team` and is configurable with
`LAB_GITHUB_TASK_LABEL`. See [GitHub's signature validation reference](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries).

The host validates the signature before processing, accepts only a public issue
from the configured repo carrying the opt-in label, and deduplicates both
deliveries and issue numbers. Open **Queued GitHub tasks** in New Project to
review them. The queue stores only the issue reference and title. It does not
pass issue bodies to agents, start a run, write to GitHub or send to Slack.

### Send product decisions to a private Slack DM

The Slack connector is off by default. In a private service config, explicitly
set the Slack app's bot token and signing secret as LAB_SLACK_BOT_TOKEN and
LAB_SLACK_SIGNING_SECRET, and the approved workspace and operator as
LAB_SLACK_TEAM_ID and LAB_SLACK_OWNER_ID. Configure the /crew-answer command to
POST to /connectors/slack/answer over HTTPS. The bot uses auth.test,
conversations.open (im:write), and chat.postMessage (chat:write). See [Slack's
signing reference](https://docs.slack.dev/authentication/verifying-requests-from-slack).

Only the host's accepted product questions are eligible. The bridge verifies
the bot's workspace and opens a DM for the configured owner. Signed responses
must come from that same owner, workspace, and the recorded DM, and must be
fresh. A reference is single-use through the existing Inbox decision write;
duplicate callbacks never start a second run. If Slack cannot confirm delivery,
the original Inbox item still works and the bridge does not blindly resend.
Slack credentials are never sent to agents.

### Keep webhook ingress separate from the operator UI

The optional `LAB_CONNECTOR_INGRESS_PORT` opens a second **loopback** listener
on a different port when a supported connector is configured. A separately
approved HTTPS proxy can forward only to this port. It accepts only POSTs to
the exact GitHub webhook and Slack answer paths. Signature validation and
replay protections still run in the normal handlers. The Dev Team UI, run
state, history, Inbox, task listings, and artifact routes are not served on
this port. Leave it unset until a private connector trial is approved.
Never forward the normal operator port to the public internet.

### Check connector configuration without turning anything on

Run `python scripts/serve.py --config path/to/service.json --check --report`
with the service's Python environment. It reports whether GitHub and Slack
settings are off, incomplete, or configured, and whether separate ingress or
optional staging login is configured. It does not open a listener, make an
external request, print repositories or credentials, or verify delivery. A
live trial still needs an explicitly approved repository, workspace, operator,
and HTTPS route to the dedicated listener.

### Protect a private staging instance

A separate `LAB_INSTANCE_DATA` staging instance can use optional HTTP Basic
authentication. Set a distinct `LAB_INSTANCE_ACCESS_TOKEN` in each instance's
private 0600 JSON service config. Generate it with
`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. Open the exact
loopback IP and port from the config and sign in as `operator`. If using SSH
forwarding, match the loopback address and port at both ends.

This token is not passed to tools or model providers. Leave connectors off and
never expose this listener to the public internet. It is a single-operator
staging login, not SaaS authentication or tenant isolation on a shared server.
Existing services without the option are unchanged.

### Reuse a project template

In **History**, choose **Save as template** on a Feature Crews run and give it a
name. In **New project**, choose the saved template to load the brief and any
trusted bundled or previously supplied offline checks. Review the brief and
start the run explicitly. The PM still staffs from the shared roster each time.
Templates do not copy repository snapshots, output folders, credentials,
saved approvals or autonomous mode.

### Draft a change to an existing public GitHub project

In **New project**, write a brief and open **Work on an existing public GitHub
project**. Enter the GitHub repository URL, a full commit SHA, and up to eight
specific UTF-8 files. The host reads public GitHub commit/tree/blob metadata
without credentials, verifies that each selected file belongs to the pinned
commit, and saves that snapshot locally. Retry and Resume reuse it.

Feature crews can only propose edits to the selected files. From **History**,
choose **Download draft patch**. The filename identifies its base commit. The
patch has not run repository code or tests and is never pushed automatically.
This first slice does not support private repos, new files, deletions, protected
paths, or uploaded checks alongside the repository input.

For a signed queued issue, choose **Use for project** to carry its verified
reference into the repo project. Choose the base and files and write the brief
separately; the issue body does not instruct agents.

A failed Feature Crews run with a retained candidate and remaining model-call
budget can offer **Recover from saved work** in History. This creates a linked run
and rebuilds from checkpointed replies when the inputs match. It does not start
from the final failed files. The original run's prior calls still count against
the new run's budget.
Each recovery started from the same original has its own cap; there is no shared
cap across those separate attempts.
Repair replies, approval gates, and independent integration checks run again.
Runs with prior Inbox decisions are not eligible, so recovery cannot drop a
product decision. The original run and its evidence stay intact.

Before retrying an archived failed Feature Crews run, an operator can run
**python -m team_agents.recheck_candidate RUN_ID** to run the original integration
checks against the exact saved candidate without starting any agents. This works only
when the original suite fingerprint still matches. The command reports the archived
and new verdicts separately, and never changes history, approves, or publishes the
candidate. Exit code 0 means pass, 1 means checks found a failure, and 2 means the
check did not run or the archived inputs are unavailable. The same local sandbox
requirements apply as for normal integration QA.

Operators can run **python -m team_agents.stage_repo_branch RUN_ID** to build
a local review branch from the retained draft. The helper fetches the exact
public parent, validates the selected originals and staged paths, and commits
only the patch to a disposable bare repository. It configures no remote for
writes, runs no repository code or tests, and does not publish or open a PR.

### Recover a stalled handoff with another roster agent

If the owner cannot satisfy a required handoff after the first repair,
Feature Crews can ask the project manager to select one alternate from the
shared roster for a narrowly scoped design patch. The consumer independently
rechecks it before building. The alternate does not inherit new permissions,
change owner seats, alter other crews' files, or ask the operator to solve
the handoff. An unsuccessful review still defers only the dependent work.

### Isolated Feature Crews artifacts

Browser runs materialize each crew's files into a private, disposable snapshot.
The owning crew publishes files; a builder receives only its declared dependency
files. Integration repair shares relevant check-owner snapshots and the files
needed for an explicit cross-crew repair request. The host validates paths and
contents and assembles exact revisions. None of this grants Feature Crews shell,
network or arbitrary host filesystem access. After a restart the host rebuilds
these temporary files from the saved replies instead of rerunning finished calls.

### Measured Feature Crews timeouts

Recorded browser runs save a bounded local sample of model attempts by stage
family, requested route, and verified upstream provider/model when available.
The record contains elapsed time, configured timeout, outcome, and reported token
usage or cost when supplied. It never contains prompts, model replies or secrets.
Elapsed time covers the whole router request. In parallel crew tasks the log
also shows the measured local wait for a worker before the task started; retries
within the same task share this dispatch sample. Serial work has no queue sample.
Provider inference and provider queue time are not inferred from either value.

Operations keeps the normal timeout for mixed or sparse samples. With at least
20 recent completions on a consistent upstream, it may raise the initial stage
timeout using p95 plus headroom, up to 360 seconds. A local timeout is a lower
bound, not a successful sample. A gateway timeout is not a reason to extend local
inference time. Model selection, the persisted call budget, and the existing
bounded retry and Stop controls are unchanged. At most 5,000 samples from the
last 30 days are retained.

A trusted operator can set `LAB_CREW_WORKERS` to 1–6 in a private service
config to measure a different local dispatch limit. The default is 3. This
controls independent tasks within **one** project, not simultaneous projects
in the same instance. It does not increase the run's model-call budget or
allow a dependent task to begin before its handoff passes.

### Inspect measured model-call timing

```sh
python -m team_agents.crew_timing_report --metrics .agents/crew_metrics.sqlite3 --days 7
```

To isolate the router's share of successful requests, compare the local crew
and Smart Router logs. This reads up to 8 MiB from the tail of each file and
matches only unambiguous request IDs whose final provider, model, and status
agree. Output is aggregate only; no request IDs or log content are printed.

```bash
python -m team_agents.router_timing_report --crew-log /path/to/dev-team.log --router-log /path/to/router.log
```

Upstream transport is not pure model inference. The remainder can include
routing and earlier attempts; the report does not tune timeouts.


The local read-only report groups attempts by stage family, requested route,
and verified model/provider. It separates successful router round-trip p50/p95
from observed local dispatch wait. It counts timeouts separately and reports
only known cost with its sample count. Unknown routes or missing timings stay
unknown, and provider-only inference is not estimated. Use the instance's
private metrics path if it does not use the default store.

### Prepare an Operations policy PR

On the operator's computer, `python -m team_agents.ops_proposal --metrics
/path/to/crew_metrics.sqlite3 --stage "web: build preview" --route smart-auto --verify`
exports a review bundle only when enough observations justify a higher
ceiling. Its patch touches only `config/crew_recovery.json`, includes the
measured route evidence, and passes the same schema check used by the server.
With `--verify`, the command reads metrics without changing them and applies
the patch only in a disposable snapshot of committed HEAD. The bundle includes
the exact base and tested policy digest. For a copyable PR title and body with
the verified patch kept in a separate JSON field, use `--pr-draft` instead of
`--verify`. The draft includes the tested base and patch digest; its prose
omits model and route identifiers. Apply the patch on a separate branch from
that base and submit it for review. The running service cannot apply, push, merge or
deploy the proposal. The host enforces an absolute 600-second
ceiling and the existing call budget still applies.

### Re-review older Inbox questions

In **Inbox**, **Return to crews** re-reviews an unanswered older batch against
the same original brief and any actual owner answers. It resumes the same
checkpoint and spends model calls only where saved inputs no longer match.
Two roles review whether a question really needs a product decision.
Once re-review succeeds, old requests are retained in the local record without
inventing answers; any genuine product decision appears as a new Inbox item.
A failed review leaves the original batch visible and retryable.
An active run or a batch already using the new Inbox format cannot be returned.

### Fictional lending browser pilot

Select **Fictional lending web app (browser checks)** when starting a new
project, or use `--feature-crews --example loan-browser-pilot`. This sample has
four feature owners and one required handoff: Funding publishes how to read the
opening principal; Servicing verifies it before building. If the interface is
missing, Funding gets one targeted repair and Servicing rechecks it. A
still-broken handoff defers its dependents without asking the operator. This is
a sample contract, not a fixed crew roster or a new requirement for custom briefs.

The browser sample pins the inter-crew function names, data shapes, and
transaction ownership before building; the app is still generated by the
assigned crews. The fixture provides a writable database volume. These
contracts apply only to the trusted sample and do not change custom briefs.

The trusted browser suite may give the involved crews up to three repair
rounds. After the first round, it only retries if Chromium reaches a later
milestone than the previous candidate. Unchanged or regressed evidence stops
automatic repair; an unavailable check never counts as progress. Custom
integration suites retain their existing single repair round.


The host also checks the web crew's design for the distinction between borrower
submission and staff-only actions. If the design conflicts, its owner repairs
it before building. The web crew must deliver the reserved root `app.py` before
browser QA. Missing or misowned required files generate a targeted repair; only
dependent builds are deferred if that repair fails.

Host-declared handoffs and cross-crew follow-up and integration-repair requests
are saved with the run checkpoint. Each cross-crew request names the owner's
work item and the requesting crew's verification step. **History →
View crew handoffs** opens a read-only record even after restart; resuming the same
run restores them in Workboard without duplicating replayed transitions. Runs
made before this change cannot recover previously unsaved events. Other Workboard
items still describe the live run only.

Prepare a trusted local Docker runtime once:

```sh
docker pull python:3.12-slim-bookworm
docker build -t lab-loan-browser:1.58.2 examples/loan_browser_pilot
```

The browser gate tests the exact assembled files in Chromium using fictional
data. It follows borrower submission, staff approval and funding, and payment
replay, then starts a fresh application container against the same disposable
SQLite database and rechecks the result. The app and browser share only an
isolated loopback, have no host mounts or secrets, and cannot reach the
internet. No image pull runs when the gate runs. A missing runtime prevents a
new run; an unavailable gate never yields a verified download. An actual
browser failure is returned to the existing integration repair workflow.
This pilot is not a production lending, security, or deployment certification.

Run the live browser regression (no model calls) after preparing the images:

```sh
LAB_TEST_BROWSER_QA=1 PYTHONPATH=tests python -B -m unittest test_browser_qa
```

### Isolated release rollback rehearsal

For two completed fictional browser runs with verified, distinct candidates:

```sh
python -m team_agents.rehearse_rollback BASE_RUN_ID REPLACEMENT_RUN_ID
```

Chromium records a payment on the base release, starts the replacement and
records another payment, then starts the base again against the same disposable
SQLite database. Both payments must survive and replay without duplication.
The JSON report records the exact artifact digests in launch order. This does
not deploy anything or read or restore a live database.

### Controlled crew recovery drill

```sh
LAB_TEST_BROWSER_QA=1 PYTHONPATH=tests python -B -m unittest \
  test_browser_qa.BrowserGateTests.test_recovery_drill_preserves_independent_work_and_finishes_browser_qa
```

This scripts one local model timeout and one rejected handoff. Independent
Funding design finishes while Intake waits, Intake retries once, and the PM
assigns the unresolved handoff to a different roster agent. The corrected
handoff is saved and the integrated fixture completes real Chromium QA.
This does not call a model provider or prove a fresh model-generated build.

### Offline GitHub-to-Slack rehearsal

```sh
PYTHONPATH=tests python -B -m unittest test_connector_loop
```

A signed issue arrives at the dedicated loopback listener and is queued once.
An independently entered brief starts a pinned project. The test reopens the
Inbox and Slack stores, clears transient run state, and verifies that a signed
reply through the listener resumes the same run without repeating finished work.
The fixture produces a draft patch and a real local Git branch based on the
pinned revision. This uses test credentials, a fake Slack transport and a local
Git fetch; it sends no messages, writes no remote branch and does not connect a
live workspace.

### Repeatable real-model restart proof

From a checkout that has this runner committed, set the same private router
environment your local Dev Team uses. Then run:

```sh
python -m team_agents.verify_loan_pilot --execute --max-calls 90
```

This spends real model calls, up to one shared budget across both processes.
It archives committed HEAD, uses a new private scratch directory, and stops
only its own first process after Intake's reply has been committed. It starts
a new process at that checkpoint and reports success only if the same run
reuses Intake and the exact saved candidate passes Chromium. It does not use
the live Dev Team's data or enable connectors. The printed scratch directory
contains `proof.json` and a private log; discard it once you no longer need
the evidence. A successful proof is for a fictional local app, not a
production certification.

### Run two independent local instances

One Dev Team web instance accepts one active project at a time. Feature crews
within a project can already work in parallel. To stage separate projects on
one computer, create an existing, distinct mode-0700 directory per instance
and use its own private service config. Set `LAB_INSTANCE_DATA` to that absolute
directory and `LAB_PORT` to a different loopback port in each config. Start
each with `python scripts/serve.py --config /path/to/its-private-config.json`.

An opt-in instance keeps its project history, Inbox, checkpoints, candidate
downloads, connector queue, run scratch space, and crew memory in its own
directory. Two serving processes cannot claim the same directory. It accepts
Feature Crews only and does not accept an arbitrary output path or permit
unrestricted host shell access. The default existing service and saved data
are unchanged, and GitHub and Slack connectors remain off in these staging
instances. This is process and storage separation for trusted local
operators, not authentication or isolation between untrusted customers.
Do not expose these staging instances to the network.
