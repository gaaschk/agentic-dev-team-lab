# The team and its memory

[Back to the README](../README.md)

## The Project Manager builds the team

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
| `spec_anchored_change` | partial | Baseline spec and scoped change supplied in the brief; the [reading-list pilot](../examples/reading_list/README.md#asdlc-pilot-evolve-a-verified-baseline) independently checks continuity |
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
shell commands, or migrations.** ([QA Verify](web-ui.md#qa-verify) is separate.) When a run has a checker:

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

## Every agent's workspace and memory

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
