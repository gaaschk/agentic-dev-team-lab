# Feature Crews

[Back to the README](../README.md)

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

## Optional offline integration QA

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

## Try the feature crews on a fictional loan application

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

## Feature crews in the web UI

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

## Releasing durable downloads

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

## Reuse a project template

In **History**, choose **Save as template** on a Feature Crews run and give it a
name. In **New project**, choose the saved template to load the brief and any
trusted bundled or previously supplied offline checks. Review the brief and
start the run explicitly. The PM still staffs from the shared roster each time.
Templates do not copy repository snapshots, output folders, credentials,
saved approvals or autonomous mode.

## Draft a change to an existing public GitHub project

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

## Recover a stalled handoff with another roster agent

If the owner cannot satisfy a required handoff after the first repair,
Feature Crews can ask the project manager to select one alternate from the
shared roster for a narrowly scoped design patch. The consumer independently
rechecks it before building. The alternate does not inherit new permissions,
change owner seats, alter other crews' files, or ask the operator to solve
the handoff. An unsuccessful review still defers only the dependent work.

## Isolated Feature Crews artifacts

Browser runs materialize each crew's files into a private, disposable snapshot.
The owning crew publishes files; a builder receives only its declared dependency
files. Integration repair shares relevant check-owner snapshots and the files
needed for an explicit cross-crew repair request. The host validates paths and
contents and assembles exact revisions. None of this grants Feature Crews shell,
network or arbitrary host filesystem access. After a restart the host rebuilds
these temporary files from the saved replies instead of rerunning finished calls.

## Measured Feature Crews timeouts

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

## Inspect measured model-call timing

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

## Prepare an Operations policy PR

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

## Re-review older Inbox questions

In **Inbox**, **Return to crews** re-reviews an unanswered older batch against
the same original brief and any actual owner answers. It resumes the same
checkpoint and spends model calls only where saved inputs no longer match.
Two roles review whether a question really needs a product decision.
Once re-review succeeds, old requests are retained in the local record without
inventing answers; any genuine product decision appears as a new Inbox item.
A failed review leaves the original batch visible and retryable.
An active run or a batch already using the new Inbox format cannot be returned.

## Fictional lending browser pilot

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

## Isolated release rollback rehearsal

For two completed fictional browser runs with verified, distinct candidates:

```sh
python -m team_agents.rehearse_rollback BASE_RUN_ID REPLACEMENT_RUN_ID
```

Chromium records a payment on the base release, starts the replacement and
records another payment, then starts the base again against the same disposable
SQLite database. Both payments must survive and replay without duplication.
The JSON report records the exact artifact digests in launch order. This does
not deploy anything or read or restore a live database.

## Controlled crew recovery drill

```sh
LAB_TEST_BROWSER_QA=1 PYTHONPATH=tests python -B -m unittest \
  test_browser_qa.BrowserGateTests.test_recovery_drill_preserves_independent_work_and_finishes_browser_qa
```

This scripts one local model timeout and one rejected handoff. Independent
Funding design finishes while Intake waits, Intake retries once, and the PM
assigns the unresolved handoff to a different roster agent. The corrected
handoff is saved and the integrated fixture completes real Chromium QA.
This does not call a model provider or prove a fresh model-generated build.

## Offline GitHub-to-Slack rehearsal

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

## Repeatable real-model restart proof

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
