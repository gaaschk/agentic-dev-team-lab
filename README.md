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
5. **QA Verify** (web UI only, see [QA Verify](docs/web-ui.md#qa-verify)): the host runs the QA plan's checks on
   the exact candidate.
6. The **Reviewer** reads the exact proposal and approved criteria and reports code blockers.

A QA plan is **not a test result**. The CLI and the `openai`/`crewai` runtimes
are previews: they never run model-proposed commands or code, so they have no
QA Verify step. In the web UI, QA Verify produces real pass/fail evidence under
the narrow limits described in [QA Verify](docs/web-ui.md#qa-verify). The
[reading-list example](examples/reading_list/README.md) has its own sandboxed
runner and execution approval.

The baseline runner is linear, synchronous, and in memory. It doesn't save
checkpoints or resume after the process exits; only recorded feature-crew runs
in the web UI can resume (see [Feature Crews](docs/feature-crews.md)). No agent decides whether to
bypass an approval; whether the Implementer's proposed files are ever written
to disk is a human-configured, host-level decision (see [Writing outputs to disk](docs/web-ui.md#writing-outputs-to-disk)), not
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

## More documentation

- [Web UI details](docs/web-ui.md): writing outputs to disk, previous projects and
  revisions, and QA Verify.
- [Spend, retries and recovery](docs/operations.md): the dollar limit per run, retries,
  and the Operations agent.
- [The team and its memory](docs/team.md): how the Project Manager builds the team, delivery
  patterns, and each agent's workspace and memory.
- [Workflow runtimes](docs/runtimes.md): the native, OpenAI Agents SDK and CrewAI runtimes.
- [Feature Crews](docs/feature-crews.md): parallel crews, integration QA, Inbox decisions,
  Resume and recovery, downloads, timing reports and the pilots.
- [Connectors and private instances](docs/connectors-and-instances.md): GitHub and Slack
  connectors, webhook ingress, staging login and separate local instances.
- [Mac mini service](docs/mac-mini-service.md): running the web UI as a boot-time service.

## Layout

- `plan_release.py`: CLI and router adapter.
- `webapp.py`: the web UI's Flask routes and run worker. Its page is
  `templates/index.html` with the page script in `templates/index.js`; the styles
  are in `static/app.css`.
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

