# Web UI details

[Back to the README](../README.md)

## Writing outputs to disk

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

## Previous projects and revisions

When automatic retries are on and a quality review or QA Verify requests changes, the
Implementer gets the rejected draft and the findings (for QA Verify, the real
process results). It revises, and the revised candidate goes through fresh
checks. Earlier approved planning is kept. Approval rejections, policy blocks,
and a QA Verify `NOT_RUN` still stop the run.

## QA Verify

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
the same run ID (see [Feature Crews](feature-crews.md#feature-crews-in-the-web-ui)).
History is stored locally in the git-ignored `.agents/project_history.sqlite3`.
Avoid putting credentials in project briefs.
