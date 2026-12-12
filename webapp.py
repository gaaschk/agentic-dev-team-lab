"""Minimal web UI for the release workflow. One run at a time, native runtime only.

Run: .venv/bin/python -m pip install -r requirements-web.txt
     .venv/bin/python webapp.py
"""

import hashlib
import json
import os
import re
import socket
import sqlite3
import sys
import shutil
import subprocess
import tempfile
import threading
import time
from functools import partial
from io import BytesIO
from pathlib import Path, PurePosixPath
from uuid import uuid4
from urllib.parse import urlparse
from zipfile import ZIP_DEFLATED, ZipFile

from flask import Flask, jsonify, render_template_string, request, send_file

from examples import EXAMPLES, load_brief, load_integration_checks
from plan_release import ask_role
from team_agents.agent_retry import AgentRetry, RunStopped
from team_agents.implementer_agent import is_safe_relative_path
from team_agents.markdown import render_document, to_html
from team_agents.operations import Operations, list_routes
from team_agents.profiles import default_agent, load_profiles
from team_agents.project_history import DECISION_TRIAGE_VERSION, ProjectHistory
from team_agents.candidate_store import CandidateStore, candidate_digest
from team_agents.decision_advice import draft_decision
from team_agents.crew_metrics import CrewMetrics, OBSERVE_CALL
from team_agents.spend import SPEND_METER, SpendMeter, metered, spend_limit
from team_agents.recovery_policy import load_cap as load_recovery_cap
from team_agents.model_config import resolve_model
from team_agents.run_checkpoint import CheckpointError, RunCheckpoint, RunLease, run_key
from team_agents.repo_input import RepoInputError, draft_patch, load_public_snapshot
from team_agents.slack_decisions import (MAX_FORM as MAX_SLACK_FORM, SlackDecisions, SlackRejected,
                                         SlackUnavailable, slack_config, validate_reply)
from team_agents.github_tasks import (MAX_BODY as MAX_WEBHOOK_BODY, DeliveryRejected, GithubTaskQueue,
                                      validate_delivery, webhook_config)
from team_agents.qa_verify import runtime_problem as qa_runtime_problem
from team_agents.workbench import CONTEXT_LIMIT, Team, clip
from team_agents.role_agents import run as native_artifacts
from team_agents.reviewer_agent import ask_agent_reviewer
from workflows.feature_crews import MODEL_TIMEOUT_SECONDS, WaitingForDecision, run as run_feature_crews
from workflows.integration_qa import IntegrationSuite, select_suite
from workflows.managed import ManagedRelease
from workflows.release import default_team
from workflows.revisions import run_delivery
from workflows.runner import Step, run as run_workflow

app = Flask(__name__)

GITHUB_REPO = "https://github.com/gaaschk/agentic-dev-team-lab"


def checkout_revision(cwd=Path(__file__).resolve().parent):
    """This checkout's HEAD and whether tracked files differ from it. Local Git
    only, never GitHub; None where Git can't tell."""

    def git(*args):
        try:
            done = subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd,
                                  capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    sha = git("rev-parse", "--verify", "HEAD")
    if not sha or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        return {"sha": None, "modified": None}
    status = git("status", "--porcelain", "--untracked-files=no")
    return {"sha": sha, "modified": None if status is None else bool(status)}


# Read once at import, so the page reports the code this process loaded, not
# what the checkout holds now. The debug reloader's child imports it afresh.
REVISION = checkout_revision()

# The roles report what they're doing (which agent, which tool call) via
# print()/stderr. Tee the current worker thread's output into its WebIO log
# too, so the page shows it, without touching every role module.
_real_stdout, _real_stderr = sys.stdout, sys.stderr
_thread_io = {}


class _TeeStream:
    def __init__(self, real):
        self.real = real

    def write(self, text):
        self.real.write(text)
        io = _thread_io.get(threading.get_ident())
        if io and text.strip():
            io.emit(text.rstrip())

    def flush(self):
        self.real.flush()


sys.stdout = _TeeStream(_real_stdout)
sys.stderr = _TeeStream(_real_stderr)


class WebIO:
    """Stands in for input()/print() so the runner can pause on a browser click."""

    def __init__(self):
        self.lock = threading.Lock()
        self.log = []
        self.stages = []
        self.next_attempt_id = 0
        self.stage_assignments = {}
        self.pending_prompt = None
        self.pending_kind = None  # "approval" or "retry": how the client should render the gate
        self.pending_stage = None  # the step whose artifact this gate asks about
        self.pending_stage_id = None
        self.pending_id = 0
        self.answer_event = threading.Event()
        self.answer = ""
        self.rejected = False  # a human answered "n" at an approval gate
        self.done = False
        self.outcome = "running"
        self.workflow = "release"
        self.verification = None
        self.project_files = ()
        self.evidence = None
        self.artifact_saved = False
        self.segment_id = uuid4().hex
        self.run_id = uuid4().hex  # Stop must name this run, so a stale tab can't stop a later one
        self.stop_event = threading.Event()
        # The run summary the page needs while a run is live.
        self.goal = ""
        self.autonomous = False
        self.keep_retrying = True
        self.output_dir = None
        self.example = None
        self.started_at = None
        self.resumed = False
        self.lease = None  # held for a recorded feature-crew run; the OS drops it if we die
        self.workboard = {}  # item identity -> latest item plus its lifecycle
        self.board_checkpoint = None

    def restore_handoffs(self, checkpoint):
        for item in checkpoint.handoff_events():
            self._apply_board(item)
        self.board_checkpoint = checkpoint

    def _apply_board(self, item):
        key = (item["id"], item.get("requirement_id"))
        entry = self.workboard.setdefault(key, {"lifecycle": []})
        entry.update({k: v for k, v in item.items() if k not in ("requirement_id", "input_digest")})
        entry["lifecycle"].append({"status": item["status"], "revision": item["revision"]})

    def post_board(self, item):
        with self.lock:
            if (self.board_checkpoint is not None and "requirement_id" in item
                    and not self.board_checkpoint.record_handoff(item)):
                return  # Cached stages may replay; do not move an already saved item backwards.
            self._apply_board(item)

    def request_stop(self, run_id, persist=None):
        with self.lock:
            if (run_id != self.run_id or self.done or self.stop_event.is_set()
                    or (persist is not None and self.artifact_saved)):
                return False
            if persist is not None:
                persist()  # acknowledge only after Stop survives a crash
            self.log.append("[operations] Stopping… whatever is already running (a model call "
                            "or command) may finish; nothing after it starts. Nothing is rolled back.")
            self.stop_event.set()
            self.answer_event.set()  # wake an open gate; under the lock so prompt() can't miss it
        return True

    def check_stop(self):
        if self.stop_event.is_set():
            raise RunStopped("Stopped by request. Completed outputs were kept; nothing was rolled back.")

    def pause(self, seconds):
        """A retry wait that Stop cuts short."""
        self.stop_event.wait(seconds)
        self.check_stop()

    def guard(self, ask):
        """No model call starts after Stop, and none's answer is used: so no
        tool step or output follows it either."""
        def call(*args, **kwargs):
            self.check_stop()
            try:
                return ask(*args, **kwargs)
            finally:
                self.check_stop()
        return call

    def emit(self, text):
        with self.lock:
            self.log.append(text)

    def assign_stage(self, stage_name, agent_id, profile):
        self._assign_stage(stage_name, {"agent": {
            "id": agent_id, "name": profile.name, "role": profile.role,
        }})

    def assign_orchestrator(self, stage_name):
        self._assign_stage(stage_name, {"executor": "orchestrator"})

    def _assign_stage(self, stage_name, assignment):
        with self.lock:
            self.stage_assignments[stage_name] = assignment
            for stage in self.stages:
                if stage["name"] == stage_name and stage["status"] in {"pending", "running"}:
                    stage.pop("agent", None)
                    stage.pop("executor", None)
                    stage.update(assignment)

    def stage_row(self, name, status):
        self.next_attempt_id += 1
        return {"name": name, "attempt_id": self.next_attempt_id, "status": status, "output": None,
                **self.stage_assignments.get(name, {})}

    def stage_snapshots(self):
        completed = set()
        snapshots = []
        for stage in reversed(self.stages):
            copy = dict(stage)
            name = stage["name"]
            key = ("integration",) if stage.get("executor") == "orchestrator" and re.fullmatch(
                r"Integration QA(?: retest(?: [0-9]+)?)?", name) else ("task", name)
            if stage["status"] == "failed" and key in completed:
                copy["impact"] = "superseded"
            if stage["status"] == "done":
                completed.add(key)
            snapshots.append(copy)
        return list(reversed(snapshots))

    def seed_stages(self, names):
        with self.lock:
            self.stages = [self.stage_row(name, "pending") for name in names]

    def add_stages(self, names):
        with self.lock:
            self.stages += [self.stage_row(name, "pending") for name in names]

    def reset_stages(self, names):
        with self.lock:
            for stage in self.stages:
                if stage["name"] in names:
                    stage.update(status="pending", output=None, html=None)

    def start_stage(self, name):
        with self.lock:
            for stage in self.stages:
                if stage["name"] == name and stage["status"] == "pending":
                    stage["status"] = "running"
                    return
            self.stages.append(self.stage_row(name, "running"))

    def defer_stage(self, name, reason):
        """A blocked dependency can prevent a task from running at all."""
        with self.lock:
            stage = next((s for s in self.stages if s["name"] == name and s["status"] == "pending"), None)
            if stage is None:
                stage = self.stage_row(name, "deferred")
                self.stages.append(stage)
            stage.update(status="deferred", output=reason, html=to_html(reason))

    def finish_stage(self, name, output, ok=True, result=None, *, waiting=False, not_run=False):
        with self.lock:
            for stage in reversed(self.stages):
                if stage["name"] == name and stage["status"] == "running":
                    stage["status"] = ("waiting" if waiting else "not_run" if not_run else
                                       "done" if ok else "failed")
                    stage["output"] = output
                    stage["html"] = to_html(result if result is not None else output)
                    return

    def prompt(self, text):
        """One open gate at a time. The client gets the gate kind (approval or
        retry) and the artifact under review — the step that finished just
        before the gate — so it can show what is being decided."""
        with self.lock:
            self.check_stop()
            low = text.lower()
            self.pending_id += 1
            self.pending_prompt = text
            self.pending_kind = "retry" if "failed. [r] retry once" in low else "approval"
            stage = next((stage for stage in reversed(self.stages)
                          if stage["status"] in ("done", "failed")), None)
            self.pending_stage = stage["name"] if stage else None
            self.pending_stage_id = stage["attempt_id"] if stage else None
            self.answer_event.clear()
        self.answer_event.wait()
        with self.lock:
            self.pending_prompt = None
            self.pending_kind = None
            self.pending_stage = None
            self.pending_stage_id = None
        self.check_stop()
        return self.answer

    def answer_prompt(self, prompt_id, value):
        """Ignore an answer that doesn't match the currently open gate (stale click or poll)."""
        with self.lock:
            if self.stop_event.is_set() or self.pending_prompt is None or prompt_id != self.pending_id:
                return False
            self.answer = value
            if self.pending_kind == "approval" and value != "y":
                self.rejected = True  # a deliberate "no": the run ends as rejected, not failed
        self.answer_event.set()
        return True


run_state = {"io": None}
run_lock = threading.Lock()
adviser_lock = threading.Lock()  # one optional model call at a time, separate from the run
# Only incomplete Feature Crews runs can resume. Explicit Stop and rejection stay final.
INTERRUPTED_STATUSES = ("started", "running")
RESUMABLE_STATUSES = (*INTERRUPTED_STATUSES, "failed", "waiting")
project_history = ProjectHistory()
private_instance = None


def configure_private_instance(root):
    """Called by the private service entrypoint, before any request is accepted."""
    global private_instance, project_history
    if private_instance is not None or run_state["io"] is not None:
        raise RuntimeError("Cannot move state for a serving instance.")
    private_instance = root
    project_history = ProjectHistory(root / "project_history.sqlite3")
    os.environ["LAB_AGENTS_HOME"] = str(root / "agent-memory")


def scratch_directory(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix, dir=private_instance))


def make_approval_prompt(io, autonomous):
    """Autonomous mode approves every project approval gate (team, plan, design,
    and the Project Manager's gates) without asking; retries use their own prompt."""

    def prompt(text):
        io.check_stop()
        if autonomous:
            io.emit(f"[autonomous] approved without asking: {text.strip()} y")
            return "y"
        return io.prompt(text)

    return prompt


def make_retry_prompt(io, autonomous, ops):
    """In an autonomous run the operations agent decides a stage failure
    (retry, reroute, or stop) instead of blocking on a human click."""

    def prompt(text):
        if autonomous:
            with io.lock:
                recent = io.log[-8:]
            return ops.stage_failed(recent)
        return io.prompt(text)

    return prompt


def build_runtime(io, autonomous, *, ask, routes=(), sleep=time.sleep, shared=None,
                  keep_retrying=False):
    """Compose the retry layers for one run. Interactive: the PR #4 behavior
    (one scoped timeout retry, then the human decides), with no silent
    per-call retries. Autonomous: the operations agent is the only retry
    decider, at both the call and the stage level, so budgets don't stack.
    keep_retrying: retries are decided as in an autonomous run (approval gates
    are unaffected), and a failed stage is retried until the run-wide limit."""
    ask = io.guard(ask)
    recovers = autonomous or keep_retrying
    ops = Operations(ask, emit=io.emit, routes=routes, sleep=sleep, autonomous=recovers,
                     keep_retrying=keep_retrying, advisor=ask)
    team = Team(ops, emit=io.emit, shared=shared)
    retry = AgentRetry(prompt=make_retry_prompt(io, recovers, ops), emit=io.emit,
                       auto_retries=0 if recovers else 1, ask_again=recovers)
    return ops, team, retry


def operations_preflight(*, verify=True):
    """The operations agent's environment check: catch misconfiguration
    before a run burns time on it, instead of a mid-run crash or timeout."""
    try:
        roster = load_profiles()
        default_team(roster)
        for job in ("team_plan", "operations"):
            default_agent(job, roster)
    except (OSError, ValueError) as exc:
        return f"[operations] Agent profiles: {exc}"
    missing = [v for v in ("SMART_ROUTER_URL", "SMART_ROUTER_API_KEY") if not os.environ.get(v)]
    if missing:
        return f"[operations] Missing environment: {', '.join(missing)}. Set them and restart the server."

    url = os.environ["SMART_ROUTER_URL"]
    parsed = urlparse(url)
    try:
        host, port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        return f"[operations] SMART_ROUTER_URL has an invalid port ({exc})."
    if parsed.scheme not in ("http", "https") or not host:
        return f"[operations] SMART_ROUTER_URL ({url!r}) isn't a valid http(s) URL with a host."
    try:
        with socket.create_connection((host, port), timeout=3):
            pass
    except OSError as exc:
        return f"[operations] Can't reach the Smart AI Router at {host}:{port} ({exc})."
    blocked = qa_runtime_problem() if verify else None
    if blocked:
        return f"[operations] QA Verify cannot run on this host: {blocked} No run was started."
    return None


def _slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "stage"


def write_stage_document(run_dir, name, result):
    """Save a stage's output as a human-readable .md, and the raw .json if it's structured."""
    run_dir.mkdir(parents=True, exist_ok=True)
    slug = _slug(name)
    (run_dir / f"{slug}.md").write_text(render_document(name, result), encoding="utf-8")
    if isinstance(result, (dict, list)):
        (run_dir / f"{slug}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


def write_implementation_files(run_dir, result, emit, folder="implementation"):
    """Materialize the Implementer's proposed files under run_dir/<folder>/.
    Every path was already validated by parse_files(); re-check and resolve
    here too, so a write can never land outside the run's own directory."""
    run_dir = run_dir.resolve()
    base = (run_dir / folder).resolve()
    if run_dir not in base.parents:  # a link planted where the folder should be
        emit(f"[operations] Skipped writing {folder}/: it leads outside the run directory.")
        return False
    base.mkdir(parents=True, exist_ok=True)
    complete = True
    for file in result.get("files", []):
        if not is_safe_relative_path(file["path"]):
            emit(f"[operations] Skipped unsafe file path: {file['path']!r}")
            complete = False
            continue
        target = (base / file["path"]).resolve()
        if target != base and base not in target.parents:
            emit(f"[operations] Skipped file path escaping the output directory: {file['path']!r}")
            complete = False
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(file["content"], encoding="utf-8")
        except OSError as exc:
            emit(f"[operations] Could not write {file['path']!r}: {exc}")
            complete = False
            continue
        emit(f"[operations] Wrote {target.relative_to(run_dir)}")
    return complete


def publish_implementation(run_dir, proposal, io):
    """Expose a complete reviewed proposal at once, or leave only the draft."""
    io.check_stop()
    with tempfile.TemporaryDirectory(prefix=".publish-", dir=run_dir) as tmp:
        staging = Path(tmp)
        if not write_implementation_files(staging, proposal, io.emit):
            raise OSError("Could not publish all reviewed files; the draft was kept.")
        with io.lock:
            io.check_stop()
            destination = run_dir / "implementation"
            if destination.exists() or destination.is_symlink():
                raise OSError("Implementation output already exists; it was left untouched.")
            (staging / "implementation").rename(destination)
            io.log.append("[operations] Published the reviewed implementation.")


def share_proposal(shared, result):
    """Give the team the whole proposal as its review copy, or none at all:
    stage it privately beside the copy, then rename it into place."""
    if shared.is_symlink():
        raise OSError("the shared workspace is a link")
    proposal_dir = shared / "proposal"
    # Whatever happens next, the previous round's copy must not pass for this one.
    # Only the link itself is removed, never what it points at.
    if proposal_dir.is_symlink() or proposal_dir.is_file():
        proposal_dir.unlink()
    elif proposal_dir.is_dir():
        shutil.rmtree(proposal_dir)
    with tempfile.TemporaryDirectory(prefix=".proposal-", dir=shared) as tmp:
        if not write_implementation_files(Path(tmp), result, lambda text: None, folder="proposal"):
            raise OSError("not every proposed file could be staged")
        # A rename never follows a link planted meanwhile; it fails instead.
        (Path(tmp) / "proposal").rename(proposal_dir)


def make_output_writer(run_dir, io, shared=None, nodes=(), preview=None, *, publish=True):
    """The runner's on_output for one workflow's nodes. Proposed code goes to
    draft/, and reaches implementation/ only after every check node in the run
    passes. Keyed by each node's job, never by its display name. preview(result)
    is what the page shows for the team plan; the saved document stays raw."""
    steps = [node for node in nodes if isinstance(node, Step)]
    jobs = {node.name: node.job for node in steps}
    checks = {node.job for node in steps if node.kind == "check"}
    seen = {"proposal": None, "passed": set(), "attempt": 0}

    def on_output(name, result, rendered, ok):
        job = jobs.get(name)
        shown = preview(result) if preview and ok and result is not None and job == "team_plan" else result
        io.finish_stage(name, rendered, ok, shown)
        if io.stop_event.is_set():
            return  # stopped: show it, but share, save, or publish nothing more
        save(name, job, result, rendered, ok)
        if shared and ok and result is not None and job == "implement":
            # Save the draft for diagnosis, but never review or publish an unstaged candidate.
            io.check_stop()
            try:
                share_proposal(shared, result)
            except OSError as exc:
                raise SystemExit(f"[operations] Could not stage the proposal for review ({exc}). "
                                 "This proposal was not reviewed or published.") from exc

    def save(name, job, result, rendered, ok):
        if not run_dir:
            return
        try:
            if not ok or result is None:
                write_stage_document(run_dir, name, rendered)
                return
            # Remember results first: a failed document write must not lose them.
            if job == "implement":
                seen["proposal"] = result
            elif job in checks:
                if result["verdict"] == "PASS":
                    seen["passed"].add(job)
                else:
                    io.emit(f"[operations] {name} returned {result['verdict']}: the code stays in draft/.")
            try:
                write_stage_document(run_dir, name, result)
            except OSError as exc:
                io.emit(f"[operations] Could not write output for {name}: {exc}")
            if job == "implement":
                seen["attempt"] += 1
                folder = "draft" if seen["attempt"] == 1 else f"draft-{seen['attempt']}"
                write_implementation_files(run_dir, result, io.emit, folder=folder)
            # A blocked security review arrives with ok=False, so never gets here.
            if publish and job in checks and seen["passed"] == checks and seen["proposal"] is not None:
                write_implementation_files(run_dir, seen["proposal"], io.emit)
        except OSError as exc:
            io.emit(f"[operations] Could not write output for {name}: {exc}")

    return on_output


def run_record(io):
    """What agents are told about a finished run when recording lessons."""
    with io.lock:
        return {
            "stages": [{"name": s["name"], "status": s["status"],
                        "output": clip(s["output"] or "", CONTEXT_LIMIT)} for s in io.stages],
            "recent_log": io.log[-15:],
        }


def candidate_store():
    """Host-owned retention, beside history and outside agent workspaces."""
    return CandidateStore(project_history.path.parent.resolve() / "candidates")


def run_spend_meter(io, workflow, record):
    """One dollar meter per run. A recorded Feature Crews run keeps its spend in the
    checkpoint, so Resume and Recovery count toward the same limit."""
    limit = spend_limit()
    if workflow != "feature-crews" or not record:
        return SpendMeter(limit)
    checkpoint = run_checkpoint(io.run_id)
    spent, unknown = checkpoint.spend()

    def persist(cost):
        try:
            checkpoint.add_spend(cost)
        except (OSError, sqlite3.Error, CheckpointError):
            pass  # the in-memory meter still enforces the limit for this process
    if spent or unknown:
        io.emit(f"[checkpoint] Earlier attempts of this run already spent ${spent:,.2f} (known).")
    return SpendMeter(limit, spent=spent, unknown=unknown, on_add=persist)


def run_checkpoint(run_id):
    """Private resume state, a sibling of project history; never in an agent workspace."""
    return RunCheckpoint(project_history.path.parent.resolve() / "run_checkpoints.sqlite3", run_id)


def run_lease(run_id):
    return RunLease(project_history.path.parent.resolve() / "run_locks", run_id)


def retain_candidate(io, files, evidence, *, record):
    """Keep the candidate and its evidence together; a bare verdict cannot verify it."""
    digest = candidate_digest(files)
    if evidence.get("candidate_digest") != digest:
        raise ValueError("Verification evidence does not match this candidate.")
    io.check_stop()
    with io.lock:
        io.check_stop()
        if record:
            candidate_store().save(io.run_id, files, evidence)
        io.project_files = tuple((f["path"], f["content"]) for f in files)
        io.verification = evidence["verdict"]
        io.evidence = evidence
        io.artifact_saved = record


def continue_waiting(run_id):
    """Only one segment may claim the run. An answer stays saved if the server is busy."""
    old = project_history.get(run_id)
    if not old or old["status"] != "waiting":
        return False, "The run is not waiting."
    questions = [q for q in project_history.decisions(run_id) if not q["reviewed_at"]]
    if not questions or any(q["answer"] is None for q in questions):
        return False, "There is an unanswered question in the Decision inbox."
    if not run_checkpoint(run_id).verify():
        return False, "This run has no reusable checkpoint."
    return start_run(old["brief"], autonomous=old["autonomous"], record=True,
                     workflow="feature-crews", example=old["example"], resume_id=run_id,
                     integration_checks=old["integration_checks"])


def start_run(goal, *, autonomous=False, output_dir=None, keep_retrying=False,
              record=False, parent_id=None, workflow="release", example=None, resume_id=None,
              reconciliation_note="", integration_checks=None, review_legacy=False, repo_snapshot=None,
              recover_replies=False):
    """Refuse to start a second run while one is still in progress, or if the
    operations agent's environment check finds something a run can't survive.
    resume_id continues a checkpointed feature-crew run under its own ID."""
    if private_instance is not None and (output_dir or workflow != "feature-crews"):
        return False, "Private instances only run Feature Crews and keep output in their own storage."
    legacy_batch = {}
    recovery_replies = 0
    with run_lock:
        current = run_state["io"]
        if current is not None and not current.done:
            return False, "A run is already in progress."

        checks = load_integration_checks(example) if example else integration_checks
        try:
            suite = select_suite(example, checks)
        except ValueError as exc:
            return False, f"Invalid integration checks: {exc}"
        error = (operations_preflight(verify=isinstance(suite, IntegrationSuite))
                 if workflow == "feature-crews" else operations_preflight())
        if error:
            return False, error
        if suite and hasattr(suite, "runtime_problem") and (blocked := suite.runtime_problem()):
            return False, f"[operations] Browser QA cannot run: {blocked} No run was started."

        io = WebIO()
        io.workflow = workflow
        # The run summary the page shows while this run is live (/state).
        io.goal = goal
        io.autonomous = autonomous
        io.keep_retrying = keep_retrying
        io.output_dir = output_dir
        io.example = example
        io.started_at = time.time()
        if resume_id is not None:
            io.run_id, io.resumed = resume_id, True
        elif record:
            try:
                io.run_id = project_history.start(goal, output_dir or "", autonomous,
                                                  keep_retrying, parent_id, workflow=workflow, example=example,
                                                  integration_checks=integration_checks, repo_snapshot=repo_snapshot)
            except (OSError, sqlite3.Error, KeyError):
                return False, "Could not save the project in local history."
        if record and workflow == "feature-crews":
            try:
                lease = run_lease(io.run_id)
                if not lease.acquire():
                    return False, "This run is already active in another server process."
                io.lease = lease
                if resume_id is not None:
                    # Re-check after claiming the run so another server cannot replace its result.
                    saved_run = project_history.get(resume_id)
                    repo_snapshot = project_history.repo_input(resume_id)
                    if (not saved_run or saved_run["workflow"] != "feature-crews"
                            or saved_run["status"] not in RESUMABLE_STATUSES
                            or candidate_store().load(resume_id) is not None
                            or not run_checkpoint(resume_id).has_budget()):
                        lease.release()
                        return False, "This feature-crew run can no longer be resumed."
                if resume_id is not None:
                    questions = project_history.decisions(io.run_id)
                    open_questions = [q for q in questions if not q["reviewed_at"] and q["answer"] is None]
                    if review_legacy:
                        if (saved_run["status"] not in {"waiting", "running"} or not open_questions
                                or any(q["details"].get("triage_version", 0) >= DECISION_TRIAGE_VERSION for q in open_questions)):
                            lease.release()
                            return False, "No older unanswered Inbox batch is available for re-review."
                        legacy_batch = {q["id"]: q["details"]["issues"] for q in open_questions}
                    elif open_questions or (saved_run["status"] == "waiting" and not questions):
                        lease.release()
                        return False, "Use the Decision inbox to answer or return the open questions."
                    history_notes = [q["details"]["prior_note"] for q in questions[:1]
                                     if q["details"].get("prior_note")]
                    history_notes += [q["answer"] for q in questions if q["answer"] is not None]
                    if reconciliation_note:
                        history_notes.append(reconciliation_note)
                    reconciliation_note = "\n\n".join(history_notes)
                if recover_replies:
                    try:
                        recovery_replies = run_checkpoint(parent_id).seed_recovery(
                            io.run_id, retry_stage=_recovery_retries_stage)
                    except (OSError, ValueError):
                        lease.release()
                        project_history.update(io.run_id, "failed")
                        return False, "The saved replies could not be reused safely. No agents started."
                io.restore_handoffs(run_checkpoint(io.run_id))
                if legacy_batch:
                    if not project_history.claim_decision_review(io.run_id, legacy_batch):
                        lease.release()
                        return False, "The Inbox changed. Refresh and try again."
                else:
                    project_history.update(io.run_id, "running")
            except (OSError, sqlite3.Error, KeyError, ValueError):
                if io.lease:
                    io.lease.release()
                return False, "Could not reserve this run for exclusive use."
        run_state["io"] = io

    # A short random suffix, not just the second-resolution timestamp, keeps two
    # runs started in the same second from colliding into one output directory.
    run_dir = Path(output_dir) / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}" \
        if output_dir else None

    def record_status(status):
        if record:
            try:
                project_history.update(io.run_id, status, run_dir)
            except (OSError, sqlite3.Error, KeyError):
                return False
        return True

    answered_at_start = sum(q["answer"] is not None for q in questions) if (
        record and workflow == "feature-crews" and resume_id is not None) else 0

    def worker():
        _thread_io[threading.get_ident()] = io
        if io.lease is None and not record_status("running"):
            io.emit("[operations] Could not update local project history.")
        outcome = "failed"
        if run_dir:
            io.emit(f"[operations] Writing this run's output to {run_dir}")
        team = scratch = meter = None
        legacy_committed = False
        try:
            meter = run_spend_meter(io, workflow, record)
            if workflow == "feature-crews":
                scratch = scratch_directory("lab-crew-workspaces-")

                def progress(name, status, result):
                    if status == "pending":
                        io.add_stages([name])
                    elif status == "running":
                        io.start_stage(name)
                    elif status == "deferred":
                        io.defer_stage(name, result)
                    else:
                        if status == "done" and name == "Feature dependencies and build waves":
                            io.start_stage(name)
                        io.finish_stage(name, result if isinstance(result, str)
                                        else json.dumps(result, indent=2), status == "done", result,
                                        waiting=status == "waiting", not_run=status == "not_run")

                metrics = CrewMetrics(project_history.path.parent / "crew_metrics.sqlite3") if record else None
                recovery_cap = load_recovery_cap()

                def observe_attempt(sample):
                    try:
                        metrics.record(sample)
                    except (OSError, sqlite3.Error, ValueError):
                        pass  # local metrics must never lose an otherwise valid model response

                def decide(*args, **kwargs):
                    # The transport emits request IDs from executor threads, not the web worker.
                    thread_id = threading.get_ident()
                    previous = _thread_io.get(thread_id)
                    _thread_io[thread_id] = io
                    observation = OBSERVE_CALL.set(observe_attempt if metrics else None)
                    spending = SPEND_METER.set(meter)
                    try:
                        if metrics and kwargs.get("timeout") == MODEL_TIMEOUT_SECONDS:
                            try:
                                recommendation = metrics.recommend(kwargs["stage"], kwargs.get("model")
                                                                   or resolve_model(), MODEL_TIMEOUT_SECONDS,
                                                                   ceiling=recovery_cap)
                            except (OSError, sqlite3.Error, ValueError):
                                recommendation = None
                            if recommendation and recommendation["timeout"] > kwargs["timeout"]:
                                kwargs["timeout"] = recommendation["timeout"]
                                io.emit(f"[operations] {kwargs['stage']}: timeout {kwargs['timeout']}s "
                                        f"from {recommendation['samples']} "
                                        f"{recommendation['provider']}/{recommendation['model']} completions "
                                        f"(p95 {recommendation['p95']}s).")
                        return io.guard(ask_role)(*args, **kwargs)
                    finally:
                        SPEND_METER.reset(spending)
                        OBSERVE_CALL.reset(observation)
                        if previous is None:
                            _thread_io.pop(thread_id, None)
                        else:
                            _thread_io[thread_id] = previous

                def ask_operator(issues, blocked_features):
                    nonlocal legacy_committed
                    details = {"issues": issues, "blocked_features": blocked_features,
                               "prior_note": reconciliation_note, "triage_version": DECISION_TRIAGE_VERSION}
                    key = hashlib.sha256(json.dumps(details, sort_keys=True).encode()).hexdigest() if issues else None
                    with io.lock:
                        io.check_stop()
                        project_history.ask_decision(io.run_id, key, details, replaces=legacy_batch)
                        legacy_committed = bool(legacy_batch)
                    if issues:
                        io.emit("Decision inbox: answer when ready. Unaffected crews can keep working.")
                        config = slack_config(os.environ)
                        if config is not None:
                            # Questions here come exclusively from the host's product review.
                            # Network delivery is best-effort and must not stall independent crews.
                            question_lines = [text for lines in issues.values() for text in lines]
                            threading.Thread(target=notify_slack_decision,
                                             args=(config, io.run_id, key, question_lines, io.emit),
                                             daemon=True).start()
                    elif legacy_batch:
                        io.emit("Older Inbox questions were reviewed and returned to the crews.")

                prompt = make_approval_prompt(io, autonomous)
                if recovery_replies:
                    io.emit(f"[checkpoint] Recovery from {parent_id}: {recovery_replies} saved replies "
                            "are available for matching inputs. Approval gates, repair and QA run again.")
                if io.resumed:
                    io.emit(f"[checkpoint] Resuming run {io.run_id}. Completed replies and approvals of "
                            "identical artifacts are reused; unfinished calls and all integration QA run again.")
                result = run_feature_crews(
                    goal, decide=decide, approve=lambda label: prompt(label).strip().lower() == "y",
                    emit=lambda message: io.emit(message) if not message.startswith("{") else None,
                    integration=suite,
                    progress=progress, check_stop=io.check_stop,
                    checkpoint=run_checkpoint(io.run_id) if record else None, board=io.post_board,
                    reconciliation_note=reconciliation_note, assignment=io.assign_stage,
                    orchestrator_task=io.assign_orchestrator,
                    ask_operator=ask_operator if record else None,
                    legacy_questions=legacy_batch or None, workspace_root=scratch,
                    adaptive_staffing=True, repo_snapshot=repo_snapshot)
                io.check_stop()
                if result is None:
                    io.emit("Feature crew plan was not approved; no implementation preview was published.")
                    outcome = "rejected"
                    return
                io.assign_orchestrator("Combined implementation preview")
                io.start_stage("Combined implementation preview")
                progress("Combined implementation preview", "done",
                         {"verification": result["verification"], **result["implementation_preview"]})
                files = result["implementation_preview"]["files"]
                evidence = result.get("retained_evidence") or (result.get("integration_evidence") or [{
                    "verdict": "NOT_RUN", "candidate_digest": candidate_digest(files), "checks": [],
                    "reason": "No host integration suite was supplied."}])[-1]
                evidence = {**evidence, "workflow": workflow,
                            "scope": (suite.scope if suite else "Draft only: no independent integration checks were supplied.")}
                if repo_snapshot and not draft_patch(repo_snapshot, files):
                    raise RepoInputError("The draft contains no changes to the selected repository files.")
                retain_candidate(io, files, evidence, record=record)
                with io.lock:
                    rejected = io.rejected
                outcome = "rejected" if rejected else (
                    "completed" if evidence["verdict"] == "PASS" or suite is None else "failed")
                return
            if run_dir:
                shared = run_dir / "workspace"
            else:  # nothing is kept, but the team still needs somewhere to work
                shared = scratch = scratch_directory("lab-run-")
            shared.mkdir(parents=True, exist_ok=True)
            ops, team, retry = build_runtime(io, autonomous, ask=metered(ask_role, meter), routes=list_routes(),
                                             shared=shared, sleep=io.pause,
                                             keep_retrying=keep_retrying)
            # The roster is read once; the nodes approved with the team are the ones that run.
            managed = ManagedRelease(decide=team, review=partial(ask_agent_reviewer, decide=team),
                                     artifact_runner=native_artifacts, qa_decide=ops,
                                     check_stop=io.check_stop)
            def assign_steps(nodes):
                roster = getattr(managed, "roster", {})
                for node in nodes:
                    if not isinstance(node, Step):
                        continue
                    if node.agent in roster:
                        io.assign_stage(node.name, node.agent, roster[node.agent])
                    elif node.agent is None and node.kind in {"check", "evidence"}:
                        io.assign_orchestrator(node.name)

            planning = managed.planning()
            assign_steps(planning)
            def start_stage(name):  # between steps: nothing new starts after Stop
                io.check_stop()
                io.start_stage(name)

            controls = dict(retry=retry, prompt=make_approval_prompt(io, autonomous), emit=io.emit,
                            on_start=start_stage,
                            on_output=make_output_writer(run_dir, io, shared, planning,
                                                         preview=managed.preview))
            io.seed_stages([planning[0].name])
            state = run_workflow(planning, {"goal": goal}, **controls)
            nodes = managed.approved_nodes(state["approved_team"])
            assign_steps(nodes)
            io.add_stages([node.name for node in nodes if isinstance(node, Step)])
            controls["on_output"] = make_output_writer(run_dir, io, shared, nodes, publish=False)
            downstream = set()
            implementation_reached = False
            for node in nodes:
                if isinstance(node, Step):
                    implementation_reached |= node.job == "implement"
                    if implementation_reached:
                        downstream.add(node.name)

            def revise(node):
                io.check_stop()
                ops.stage_failures += 1
                if ops.exhausted():
                    raise SystemExit(f"Recovery limit reached ({ops.limit_text()}). No implementation was published.")
                io.emit(f"[operations] {node.name} requested changes; revising before a fresh review.")
                io.reset_stages(downstream)
                # The next review must prepare against the revised copy, not reuse old tests.
                team.checked.clear()
            final = run_delivery(nodes, state, revise=revise if keep_retrying else None, **controls)
            io.check_stop()
            if "proposal" in final:
                files = final["proposal"]["files"]
                evidence = final.get("qa_verify") or {
                    "verdict": "NOT_RUN", "candidate_digest": candidate_digest(files), "checks": [],
                    "reason": "No host QA execution evidence is available."}
                evidence = {**evidence, "workflow": workflow,
                            "scope": "Planned acceptance checks in an offline Python CLI sandbox; no deployment checks.",
                            "reviews": {node.output: final[node.output] for node in nodes
                                        if isinstance(node, Step) and node.kind == "check"
                                        and node.output != "qa_verify" and node.output in final}}
                retain_candidate(io, files, evidence, record=record)
                if run_dir:
                    publish_implementation(run_dir, final["proposal"], io)
            outcome = "completed"
        except WaitingForDecision:
            outcome = "waiting"
            io.emit("Independent work is checkpointed. Waiting for a decision before integration.")
        except SystemExit as exc:
            io.emit(str(exc))
        except (OSError, ValueError) as exc:
            io.emit(f"[operations] Run stopped: {exc}")
        finally:
            try:
                completed = outcome == "completed"
                if team and team.notes and not team.memory_down and not io.stop_event.is_set():
                    if team.records_lessons(completed):
                        io.emit("[team] Agents are recording lessons from this run…")
                        team.reflect(run_record(io), completed=completed)
                    elif team.memory == "lean":
                        io.emit("[team] Run completed; agents record lessons only after runs that "
                                "don't complete (LAB_AGENT_MEMORY=lean).")
            except RunStopped as exc:
                io.emit(str(exc))
            except Exception as exc:
                io.emit(f"[team] Couldn't record lessons ({exc}).")
            finally:
                if meter is not None and (meter.spent or meter.unknown):
                    io.emit(f"[operations] {meter.summary()}")
                if scratch:
                    shutil.rmtree(scratch, ignore_errors=True)
                del _thread_io[threading.get_ident()]
                with io.lock:  # not reentrant: read io.rejected before this block
                    # A Stop after delivery only cuts the optional lessons short.
                    if outcome != "completed" and io.stop_event.is_set():
                        outcome = "stopped"
                    elif outcome == "failed" and io.rejected:
                        # A rejection at any gate is a decision, not a failure.
                        outcome = "rejected"
                    if (legacy_batch and not legacy_committed and outcome == "failed"
                            and not io.artifact_saved):
                        outcome = "waiting"
                    io.outcome = outcome
                    recorded = record_status(outcome)
                    io.done = True
                if not recorded:
                    io.emit("[operations] Could not update local project history.")
                if io.lease:  # release before launching a new segment
                    io.lease.release()
                if recorded and outcome == "waiting":
                    try:
                        decisions = project_history.decisions(io.run_id)
                        if sum(q["answer"] is not None for q in decisions) > answered_at_start:
                            continue_waiting(io.run_id)
                    except (OSError, sqlite3.Error, ValueError):
                        io.emit("The decision is saved. Continue the run from the inbox.")

    threading.Thread(target=worker, daemon=True).start()
    return True, None


PAGE = """
<!doctype html>
<html lang="en">
<head>
<title>Agentic Dev Team Lab</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="{{ url_for('static', filename='app.css') }}">
</head>
<body>
<a class="skip-link" href="#main">Skip to workspace</a>
<aside class="sidebar" aria-label="Workspace navigation">
  <a class="brand" href="#new-project" aria-label="Agentic Dev Team Lab home">
    <span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span>
    <span>Agentic Dev Team<span class="brand-subtitle">Lab workspace</span></span>
  </a>
  <nav aria-label="Views">
    <a class="nav-link active" href="#new-project" aria-current="page"><span aria-hidden="true">＋</span> New project</a>
    <a class="nav-link" href="#current-run"><span aria-hidden="true">▷</span> Current run <small id="run-nav-dot" hidden aria-label="In progress"></small></a>
    <a class="nav-link" href="#decisions"><span aria-hidden="true">?</span> Inbox <small id="inbox-nav-count" hidden></small></a>
    <a class="nav-link" href="#history"><span aria-hidden="true">◷</span> History</a>
    <a class="nav-link" href="#log-details"><span aria-hidden="true">≋</span> Activity</a>
  </nav>
  <div class="sidebar-note"><span class="connection-dot" aria-hidden="true"></span> Your development workspace
    <p>From an idea to a candidate you can inspect, test, and download.</p>
  </div>
</aside>
<main id="main" tabindex="-1">
  <header class="workspace-header">
    <span>Development workspace</span>
    <span class="lab-label">Agentic Dev Team Lab</span>
  </header>
  <div class="workspace-content">
    <div class="workspace-gate">
        <div id="gatebar" role="alert">
          <h2 id="gatebar-title" tabindex="-1" hidden></h2><span id="gatebar-text"></span>
          <div id="gate-inner"><span id="gatebar-buttons"></span><button id="gatebar-view" hidden type="button"></button></div>
        </div>
      </div>
    <section id="new-project" class="project-section" data-workspace-view aria-labelledby="project-heading">
      <div class="page-heading"><div><h1 id="project-heading">What are we building?</h1>
        <p>Give your team a clear starting point. Follow the work as it takes shape.</p></div>
      </div>
      <div class="project-grid">
        <form id="start" onsubmit="event.preventDefault(); startRun();">
          <div class="composer-heading"><h2 id="brief-heading">Your project brief</h2>
            <label class="brief-source" for="example">Start from
              <select id="example"><option value="">Write your own brief</option><optgroup label="Sample briefs">
                {% for name, sample in examples.items() %}<option value="{{ name }}">{{ sample.title }}</option>{% endfor %}
              </optgroup></select>
            </label>
          </div>
          <div class="brief-source">
            <label for="saved-template">Saved template</label>
            <select id="saved-template"><option value="">Choose a saved template</option></select>
            <p class="hint" id="template-note" role="status" hidden></p>
          </div>
          <p class="brief-note hint" id="brief-note" role="status" hidden></p>
          <label class="sr-only" for="goal">Project brief</label>
          <textarea id="goal" placeholder="What should your software do, and who is it for?&#10;&#10;Describe the problem, the outcome you want, and anything the team should keep in mind."></textarea>
          <details class="advanced-settings" id="repo-source">
            <summary>Work on an existing public GitHub project</summary>
            <p class="hint">Pin a commit and select up to eight source files. Output is a draft patch. Nothing is pushed or executed.</p>
            <label for="repo-url">Repository URL</label>
            <input type="url" id="repo-url" placeholder="https://github.com/owner/repository">
            <label for="repo-commit">Full commit SHA</label>
            <input type="text" id="repo-commit" maxlength="40" spellcheck="false">
            <label for="repo-files">Selected file paths, one per line</label>
            <textarea id="repo-files" rows="3" spellcheck="false"></textarea>
            <p id="repo-task-hint" class="hint" role="status" hidden></p>
          </details>
          <details class="advanced-settings" id="github-task-list" hidden>
            <summary>Queued GitHub tasks</summary>
            <p class="hint">Signed labeled issues only. Nothing starts automatically.</p>
            <ul id="github-tasks"></ul>
          </details>
          <div class="composer-bottom">
            <label class="autonomy-option" for="autonomous"><input type="checkbox" id="autonomous"><span><strong>Run autonomously</strong><span>Skip project approval prompts. Configured checks still run.</span></span></label>
            <p id="start-error" role="alert" hidden></p>
            <div class="start-actions"><button class="primary-action" type="submit">Start project <span aria-hidden="true">↗</span></button><span id="start-run-hint">You can stop a run at any time.</span></div>
          </div>
          <details class="advanced-settings" id="advanced-settings">
            <summary>Advanced settings <span>Optional verification and build details</span></summary>
            <div class="settings-content">
              <div id="integration-checks-row">
                <label for="integration-checks">Independent integration checks (optional)</label>
                <p class="hint" id="checks-help">Leave this blank to build a draft. Upload a JSON file only if you have checks for a Python command-line app. Each check names a feature, runs a command and checks its output. This field does not test web pages.</p>
                <input type="file" id="integration-checks" accept=".json,application/json" aria-describedby="checks-help">
                <p class="hint"><a href="{{ url_for('sample_checks', example='loan-crew-pilot') }}" download>Download example checks</a> for the fictional loan CLI. Select that sample above to try them without uploading anything.</p>
              </div>
              <div class="build-details"><h3>Build details</h3><p id="revision">Running commit:
              {% if revision.sha %}<code title="{{ revision.sha }}">{{ revision.sha[:12] }}</code>
              {% if revision.modified %}<strong>plus local tracked changes (not exactly this commit)</strong>{% elif revision.modified is none %}(local changes unknown){% endif %}
              <a href="{{ repo }}/compare/{{ revision.sha }}...main" target="_blank" rel="noopener">GitHub: Compare with main</a>
              {% else %}unknown (Git unavailable){% endif %}</p></div>
            </div>
          </details>
        </form>
        <aside id="workspace-empty" class="workspace-guide" aria-label="What happens next">
          <div class="guide-illustration" aria-hidden="true"><span class="guide-line"></span><span class="guide-line"></span><span class="guide-line"></span><span class="guide-node">✓</span></div>
          <h2>A team, with a plan.</h2>
          <p>Start with the outcome. Your team works through the scope, design, implementation, and checks.</p>
          <ol class="guide-steps"><li><strong>Define the work</strong><span>A plan and team tailored to your brief.</span></li><li><strong>Follow the decisions</strong><span>See each stage and its output here.</span></li><li><strong>Inspect the result</strong><span>Download the candidate with its QA evidence.</span></li></ol>
          <p class="guide-footnote">A completed run is not a deployment. Verification reports show exactly what was checked.</p>
        </aside>
      </div>
    </section>
    <section id="current-run" data-workspace-view aria-labelledby="current-run-title" hidden>
      <div class="page-heading"><h1 id="current-run-title">Current run</h1></div>
      <p id="no-active-run" class="workspace-empty-message">No run in this session. <a href="#new-project">Start a project</a> or <a href="#history">open project history</a>.</p>
      <div id="bars">
        <div id="run-header" hidden>
          <div><strong>Current run</strong> <span id="run-header-workflow"></span><span id="run-header-badge" hidden>Autonomous</span></div>
          <div id="run-header-brief"></div>
          <a id="run-header-view-brief" target="_blank" rel="noopener">View brief (new tab)</a>
          <div id="run-header-meta"></div>
        </div>
        <div id="runbar">
          <span id="run-status" role="status" tabindex="-1"></span>
          <a id="run-inbox-link" href="#decisions" hidden>Open inbox</a>
          <button id="stop-btn" onclick="stopRun()">Stop run</button>
          <a id="download-project" download hidden>Download project</a>
        </div>
      </div>
    <section id="run-results" class="results-section" aria-labelledby="results-heading" hidden>
      <div class="section-heading">
        <h2 id="results-heading">Run workspace</h2>
        <div class="run-views" aria-label="Run views">
          <button type="button" data-run-view="timeline" aria-pressed="true">Timeline</button>
          <button type="button" data-run-view="workboard" aria-pressed="false">Workboard <span id="workboard-count"></span></button>
        </div>
      </div>
      <div id="run-timeline" class="layout"><div class="timeline-panel"><h3 id="timeline-heading">Run timeline</h3><ul id="agent-list" aria-labelledby="timeline-heading" tabindex="0"></ul></div>
        <div class="detail-panel"><div class="detail-header"><div><span id="detail-title">Select a task</span><span id="detail-assignee" class="task-assignee" hidden></span></div><span class="detail-controls"><button id="copy-btn" style="display:none">Copy</button><label><input type="checkbox" id="follow-checkbox" checked> Follow run</label></span></div><div id="detail-output" tabindex="0"></div></div>
      </div>
      <section id="workboard" class="workboard-panel" aria-labelledby="workboard-heading" hidden>
        <h3 id="workboard-heading">Workboard</h3>
        <p>See who asked for a change, who owns it, and whether the revision passed verification.</p>
        <p id="workboard-empty">No crew requests or checks yet.</p>
        <ol id="workboard-list"></ol>
      </section>
    </section>
    </section>
    <section id="decisions" data-workspace-view aria-labelledby="decisions-title" hidden>
      <div class="page-heading"><h1 id="decisions-title">Decision inbox</h1>
        <p>Answer open questions while independent crews keep working.</p></div>
      <div class="workspace-card">
        <p id="decision-count" class="workspace-meta">Loading questions…</p>
        <div id="decision-list"></div><p id="decision-feedback" role="status"></p>
      </div>
    </section>
    <section id="history" data-workspace-view aria-labelledby="history-title" hidden>
      <div class="page-heading"><h1 id="history-title">Project history</h1>
        <p>View briefs, download results, or resume eligible runs.</p></div>
      <div class="workspace-card"><p id="history-feedback" role="status"></p><ul id="history-list"></ul></div>
    </section>
    <section id="log-details" data-workspace-view aria-labelledby="log-summary" hidden>
      <div class="page-heading"><h1 id="log-summary">Activity log</h1><p>Live events for the current run.</p></div>
      <details class="advanced-settings" id="connector-catalog">
        <summary>Connectors</summary>
        <p class="hint">Configured means server settings are present, not that delivery was verified.</p>
        <dl>
          <dt>GitHub issue intake <strong>{{ "Configured" if github_configured else "Off" }}</strong></dt>
          <dd>Queues signed issues from the configured public repository. You choose which tasks to start.</dd>
          <dt>Slack decision replies <strong>{{ "Configured" if slack_configured else "Off" }}</strong></dt>
          <dd>Sends product questions to the configured owner's private chat. Inbox keeps the questions and replies.</dd>
        </dl>
      </details>
      <pre id="log" tabindex="0" aria-label="Run activity"></pre>
    </section>
  </div>
</main>

<script>
let stages = [];
let selected = null;
let following = true;
let pendingId = null;
let answering = false;
let lastLogLength = 0;
let lastRenderedKey = null;
let lastRenderedOutput = null;
let runId = null;
let pollFailures = 0;
let gateOpener = null;  // where focus was before the gate opened; restored when it closes
let undownloadedResults = false;  // finished results on this page that were never downloaded
const downloadedRunIds = new Set();  // runs whose ZIP was downloaded in this tab

function showStartError(message) {
  const box = document.getElementById('start-error');
  box.textContent = String(message || '').replace(/\\[operations\\]\\s*/g, '');
  box.hidden = false;
}

const sampleBriefs = {{ examples | tojson }};
const briefSelect = document.getElementById('example');
const briefInput = document.getElementById('goal');
let activeSample = '';
let customBrief = briefInput.value;
function updateBriefForm() {
  if (!activeSample) customBrief = briefInput.value;
  activeSample = briefSelect.value;
  const sample = sampleBriefs[activeSample];
  briefInput.value = sample ? sample.brief : customBrief;
  briefInput.readOnly = Boolean(sample);
  document.getElementById('brief-heading').textContent = sample ? 'Sample project brief' : 'Your project brief';
  document.getElementById('integration-checks-row').hidden = Boolean(sample);
  const note = document.getElementById('brief-note');
  note.hidden = !sample;
  note.textContent = !sample ? '' : (sample.has_checks
    ? 'Read-only sample. Its integration checks run automatically.'
    : 'Read-only sample. No bundled checks; the result will be a draft.');
}
const templateSelect = document.getElementById('saved-template');
const templateNote = document.getElementById('template-note');
let templateChecks;
let selectedGithubIssue;
const repoUrlInput = document.getElementById('repo-url');
const repoTaskHint = document.getElementById('repo-task-hint');
function clearRepoIssue() {
  selectedGithubIssue = undefined;
  repoTaskHint.hidden = true;
}
repoUrlInput.addEventListener('input', clearRepoIssue);

async function refreshTemplates() {
  try {
    const response = await fetch('/templates', {cache: 'no-store'});
    if (!response.ok) return;
    const {templates} = await response.json();
    const previous = templateSelect.value;
    templateSelect.replaceChildren(new Option('Choose a saved template', ''),
      ...templates.map(template => new Option(template.name, template.id)));
    templateSelect.value = previous;
  } catch { /* Saving or loading a template does not block custom projects. */ }
}

templateSelect.addEventListener('change', async () => {
  const id = templateSelect.value;
  templateChecks = undefined;
  templateNote.hidden = true;
  if (!id) return;
  try {
    const response = await fetch('/templates/' + encodeURIComponent(id), {cache: 'no-store'});
    if (!response.ok) throw new Error();
    const template = await response.json();
    if (templateSelect.value !== id) return;
    briefSelect.value = template.example || '';
    updateBriefForm();
    if (!template.example) {
      briefInput.value = template.brief;
      customBrief = template.brief;
      templateChecks = template.integration_checks;
    }
    document.getElementById('autonomous').checked = false;
    document.getElementById('integration-checks').value = '';
    clearRepoIssue();
    for (const field of ['repo-url', 'repo-commit', 'repo-files']) {
      document.getElementById(field).value = '';
    }
    templateNote.textContent = templateChecks
      ? 'Loaded template and saved offline checks. Review the brief before starting.'
      : 'Loaded template. Review the brief before starting.';
    templateNote.hidden = false;
  } catch {
    if (templateSelect.value !== id) return;
    templateNote.textContent = 'Could not load this template.';
    templateNote.hidden = false;
  }
});
briefSelect.addEventListener('change', () => {
  templateSelect.value = '';
  templateChecks = undefined;
  templateNote.hidden = true;
  updateBriefForm();
});
updateBriefForm();
refreshTemplates();

async function refreshGithubTasks() {
  try {
    const response = await fetch('/connectors/github/tasks', {cache: 'no-store'});
    if (!response.ok) return;
    const {enabled, tasks} = await response.json();
    document.getElementById('github-task-list').hidden = !enabled;
    const list = document.getElementById('github-tasks');
    list.replaceChildren();
    if (enabled && !tasks.length) {
      const row = document.createElement('li');
      row.textContent = 'No labeled issues queued yet.';
      list.append(row);
    }
    for (const task of tasks) {
      const row = document.createElement('li');
      const link = document.createElement('a');
      link.textContent = '#' + task.number + ' ' + task.title;
      link.href = task.url;
      link.target = '_blank';
      link.rel = 'noopener';
      const prepare = document.createElement('button');
      prepare.type = 'button';
      prepare.textContent = 'Use for project';
      prepare.onclick = () => {
        selectedGithubIssue = task.number;
        repoUrlInput.value = task.url.slice(0, task.url.lastIndexOf('/issues/'));
        document.getElementById('repo-commit').value = '';
        document.getElementById('repo-files').value = '';
        if (briefSelect.value) {
          briefSelect.value = '';
          updateBriefForm();
        }
        templateSelect.value = '';
        templateChecks = undefined;
        templateNote.hidden = true;
        document.getElementById('repo-source').open = true;
        repoTaskHint.textContent = 'Issue #' + task.number
          + ' linked. Choose the base SHA and files, then write your brief. The issue body is not used as instructions.';
        repoTaskHint.hidden = false;
        document.getElementById('repo-commit').focus();
      };
      row.append(link, prepare);
      list.append(row);
    }
  } catch { /* No task queue is required to start a project. */ }
}

refreshGithubTasks();
const workspaceViews = [...document.querySelectorAll('[data-workspace-view]')];
let workspaceView;
const viewScroll = new Map();

function showWorkspace(id, {navigate = false, focus = false} = {}) {
  const target = workspaceViews.find(view => view.id === id) || workspaceViews[0];
  if (navigate && location.hash !== '#' + target.id) {
    history.pushState(null, '', '#' + target.id);
  }
  const changed = workspaceView !== target.id;
  if (changed && workspaceView) viewScroll.set(workspaceView, window.scrollY);
  workspaceView = target.id;
  for (const view of workspaceViews) view.hidden = view !== target;
  for (const link of document.querySelectorAll('.nav-link')) {
    const active = link.hash === '#' + target.id;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (focus) {
    const title = target.querySelector('h1');
    title.tabIndex = -1;
    title.focus({preventScroll: true});
  }
  if (changed) {
    window.scrollTo({top: viewScroll.get(target.id) || 0, behavior: 'instant'});
    if (target.id === 'history') loadHistory();
    if (target.id === 'decisions') updateInbox();
  }
}

// In-page navigation keeps the run, selected task, and unsent drafts mounted.
document.addEventListener('click', event => {
  const link = event.target.closest('a[href^="#"]');
  if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey
      || event.shiftKey || event.altKey) return;
  if (link.classList.contains('skip-link')) {
    event.preventDefault();
    document.getElementById('main').focus({preventScroll: true});
    return;
  }
  if (!workspaceViews.some(view => '#' + view.id === link.hash)) return;
  event.preventDefault();
  showWorkspace(link.hash.slice(1), {navigate: true, focus: true});
});
window.addEventListener('hashchange', () => showWorkspace(location.hash.slice(1), {focus: true}));
if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

function openCurrentRun() {
  showWorkspace('current-run', {navigate: true, focus: true});
}

function showRunView(view) {
  document.getElementById('run-timeline').hidden = view !== 'timeline';
  document.getElementById('workboard').hidden = view !== 'workboard';
  for (const button of document.querySelectorAll('[data-run-view]')) {
    button.setAttribute('aria-pressed', String(button.dataset.runView === view));
  }
}
document.querySelectorAll('[data-run-view]').forEach(button => {
  button.onclick = () => showRunView(button.dataset.runView);
});

function startButton() { return document.querySelector('#start button'); }

async function startRun() {
  startButton().disabled = true;
  document.getElementById('start-error').hidden = true;
  const goal = document.getElementById('goal').value;
  const autonomous = document.getElementById('autonomous').checked;
  const example = briefSelect.value;
  if (!example && !goal.trim()) {  // client-side: say what's missing, not a server round trip
    showStartError('Enter a project brief first.');
    startButton().disabled = false;
    document.getElementById('goal').focus();
    return;
  }
  // H3: starting a new run discards the previous run's on-page results. Say so once.
  if (undownloadedResults && !startButton().dataset.warned) {
    startButton().dataset.warned = '1';
    showStartError('Starting a new run replaces the current results. '
      + 'Download them or copy what you need first, then press Start again.');
    startButton().disabled = false;
    return;
  }
  startButton().dataset.warned = '';
  let integration_checks = !example && templateSelect.value ? templateChecks : undefined;
  const url = document.getElementById('repo-url').value.trim();
  const repo = url ? {url, commit: document.getElementById('repo-commit').value.trim(),
    paths: document.getElementById('repo-files').value.split(/\\r?\\n/).map(x => x.trim()).filter(Boolean),
    issue_number: selectedGithubIssue}
    : undefined;
  const checkFile = !example && document.getElementById('integration-checks').files[0];
  if (checkFile) {
    try {
      if (checkFile.size > 256 * 1024) throw new Error();
      integration_checks = JSON.parse(await checkFile.text());
      if (!Array.isArray(integration_checks)) throw new Error();
    } catch {
      showStartError('Choose a valid JSON array of checks, at most 256 KiB.');
      startButton().disabled = false;
      return;
    }
  }
  try {
    const res = await fetch('/start', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({goal: example ? '' : goal, autonomous, workflow: 'feature-crews', example,
                            integration_checks, repo})});
    const body = await res.json();
    if (!body.ok) {
      showStartError(body.error || 'A run is already in progress.');
      startButton().disabled = false;
      return;
    }
  } catch {
    showStartError('Could not reach the server. Check that it is running, then try again.');
    startButton().disabled = false;
    return;
  }
  document.getElementById('start-error').hidden = true;
  resetRunView();
  openCurrentRun();
  poll();
}

async function answer(value) {
  if (answering || pendingId === null) return;
  answering = true;
  document.querySelectorAll('#gatebar-buttons button').forEach(b => b.disabled = true);
  await fetch('/answer', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({value, prompt_id: pendingId, run_id: runId})});
  answering = false;
}

async function stopRun() {
  if (!runId) return;
  // Irreversible, and its text is easy to hit by accident: confirm inline first.
  const button = document.getElementById('stop-btn');
  if (button.dataset.confirming) {
    button.dataset.confirming = '';
    button.textContent = 'Stop run';
    await fetch('/stop', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run_id: runId})});
    return;
  }
  button.dataset.confirming = '1';
  button.textContent = 'Confirm: end this run?';
  setTimeout(() => {
    if (button.dataset.confirming) {
      button.dataset.confirming = '';
      button.textContent = 'Stop run';
    }
  }, 6000);
}

function outcomeCopy(state) {
  if (state.outcome === 'completed') {
    return state.workflow === 'feature-crews'
      ? (state.verification === 'PASS' ? 'Feature crews completed. Integration QA passed.'
                                       : 'Draft only. No independent integration checks ran.')
      : (state.verification === 'PASS' ? 'Completed. Planned acceptance checks passed.'
                                       : 'Workflow finished. Acceptance checks not run; download is a draft.');
  }
  if (state.outcome === 'waiting') return 'Waiting for your decision. Independent work is saved. Open the Decision inbox.';
  if (state.outcome === 'rejected') return 'You rejected at an approval gate. Nothing ran after it.';
  if (state.outcome === 'stopped') return 'Stopped. Completed outputs were kept; nothing was rolled back.';
  if (state.outcome === 'failed') {
    if (state.workflow === 'feature-crews' && state.verification) {
      return state.verification === 'NOT_RUN'
        ? 'Integration QA could not run. See the evidence.'
        : 'Integration QA did not pass. See the evidence.';
    }
    return 'Did not complete. See the activity log or retry in Previous projects.';
  }
  return 'Run ended.';
}

function renderRunHeader(state) {
  const header = document.getElementById('run-header');
  header.hidden = !state.run_id;
  if (!state.run_id) return;
  document.getElementById('run-header-workflow').textContent =
    state.workflow === 'feature-crews' ? 'Feature crews' : 'Sequential release';
  document.getElementById('run-header-badge').hidden = !state.autonomous;
  const brief = ((state.example_title || state.goal_excerpt) || '').trim();
  document.getElementById('run-header-brief').textContent = brief ? 'Brief: ' + brief : '';
  document.getElementById('run-header-view-brief').href = projectBriefURL(state.run_id);
  const bits = [];
  if (state.keep_retrying) bits.push('Auto-retry on');
  if (state.output_dir) bits.push('Outputs: ' + state.output_dir);
  if (state.example_title) bits.push('Bundled example');
  if (state.resumed) bits.push('Resumed under the same run ID');
  if (state.verification_scope) bits.push('Verification scope: ' + state.verification_scope);
  if (state.elapsed_seconds != null) {
    const total = Math.floor(state.elapsed_seconds);
    bits.push('Elapsed: ' + Math.floor(total / 60) + 'm ' + (total % 60) + 's');
  }
  document.getElementById('run-header-meta').textContent = bits.join(' \\u00b7 ');
}

function renderRunBar(state) {
  runId = state.run_id;
  renderRunHeader(state);
  document.getElementById('runbar').style.display = runId ? 'flex' : 'none';
  document.getElementById('no-active-run').hidden = Boolean(runId);
  document.getElementById('run-nav-dot').hidden = state.done;
  document.getElementById('start-run-hint').textContent = state.done
    ? 'You can stop a run at any time.' : 'Another project is running. You can draft your brief here.';
  document.getElementById('run-inbox-link').hidden = state.outcome !== 'waiting';
  const download = document.getElementById('download-project');
  download.hidden = !state.download_url;
  if (state.download_url) {
    download.href = state.download_url;
    download.textContent = state.verification === 'PASS'
      ? 'Download project (QA passed)'
      : (state.verification === 'CHANGES_REQUIRED' ? 'Download draft (QA did not pass)'
                                                   : 'Download draft (QA not run)');
    download.onclick = () => { downloadedRunIds.add(state.run_id); };
    // Retained downloads remain in history; warn only for unretained results.
    undownloadedResults = !state.artifact_saved && !downloadedRunIds.has(state.run_id);
  } else {
    download.removeAttribute('href');
    // H3: a finished release run without a folder keeps its stage documents
    // only on this page; flag it so Start and Retry can warn first.
    undownloadedResults = state.done && !state.output_dir
      && (state.workflow === 'release' ? state.outcome === 'completed' : Boolean(state.verification));
  }
  const button = document.getElementById('stop-btn');
  button.style.display = state.done && state.outcome !== 'waiting' ? 'none' : '';
  button.disabled = state.stopping;
  document.getElementById('run-status').textContent = state.done
    ? outcomeCopy(state)
    : (state.stopping ? 'Stopping\\u2026 a model call or command already running may finish first; nothing after it starts.'
                      : (state.workflow === 'feature-crews' ? 'Running feature crews.' : 'Running.'));
}

function gateTitle(kind, stage, promptText) {
  if (kind === 'retry') return 'Recovery decision: a step failed';
  // Name the artifact, not the agent: release prompts say "Approve this plan?" etc.
  const match = /approve these? ([a-z ]+?)\\?/i.exec(promptText || '');
  const artifact = match ? match[1].trim() : (stage ? stage + ' output' : 'this artifact');
  return 'Review the ' + artifact + ' before approving';
}

function renderGateButtons(kind) {
  const buttons = kind === 'retry'
    ? [['r', 'Retry this step'], ['a', 'Retry automatically for this run'], ['s', 'End run']]
    : [['y', 'Approve and continue'], ['n', 'Reject and end run']];
  const container = document.getElementById('gatebar-buttons');
  container.replaceChildren();
  for (const [value, label] of buttons) {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    b.onclick = () => { restoreGateFocus(); answer(value); };
    container.appendChild(b);
  }
  return buttons;
}

function restoreGateFocus() {
  const status = document.getElementById('run-status');
  if (gateOpener && document.contains(gateOpener) && !gateOpener.closest('[hidden]')
      && typeof gateOpener.focus === 'function') {
    gateOpener.focus({preventScroll: true});
  } else if (status && workspaceView === 'current-run') {
    status.focus?.({preventScroll: true});
  }
  gateOpener = null;
}

function renderGate(state) {
  const bar = document.getElementById('gatebar');
  if (state.pending_prompt) {
    if (pendingId !== state.pending_id) {
      pendingId = state.pending_id;
      const kind = state.pending_kind || (state.pending_prompt.includes('[r] Retry') ? 'retry' : 'approval');
      const title = document.getElementById('gatebar-title');
      const view = document.getElementById('gatebar-view');
      gateOpener = document.activeElement;
      title.textContent = gateTitle(kind, state.pending_stage, state.pending_prompt);
      title.hidden = false;
      // The raw CLI prompt stays for parity; the title above carries the meaning.
      document.getElementById('gatebar-text').textContent = state.pending_prompt;
      const buttons = renderGateButtons(kind);
      bar.classList.toggle('stop', kind === 'retry');
      bar.style.display = 'block';
      document.title = '(!) Approval needed';
      // H1: show the artifact this gate decides on, even if follow is off.
      const gateAttempt = state.pending_stage_id ?? [...stages].reverse().find(s => s.name === state.pending_stage)?.attempt_id;
      if (gateAttempt !== undefined && gateAttempt !== null && stages.some(s => s.attempt_id === gateAttempt)) {
        selected = gateAttempt;
        renderList();
        renderDetail();
        view.textContent = 'View artifact';
        view.hidden = false;
        view.onclick = () => {
          openCurrentRun();
          showRunView('timeline');
          selected = gateAttempt;
          following = false;
          document.getElementById('follow-checkbox').checked = false;
          renderList();
          renderDetail();
          document.getElementById('detail-output').focus();
        };
      } else {
        view.hidden = true;
      }
      // H2: never park focus on Approve/Retry; the title (non-committing) gets it.
      if (workspaceView === "current-run") title.focus();
    }
  } else {
    if (pendingId !== null && bar.contains(document.activeElement)) restoreGateFocus();
    pendingId = null;
    bar.style.display = 'none';
    document.title = 'Agentic Dev Team Lab';
  }
}

function statusGlyph(status) {
  return {deferred: '\\u2013', pending: '\\u25cb', running: '\\u25cf', done: '\\u2713', failed: '\\u2717'}[status] || '\\u25cb';
}

function ensureRows(attemptIds) {
  document.getElementById('run-results').hidden = attemptIds.length === 0;
  const list = document.getElementById('agent-list');
  if (list.children.length === attemptIds.length && attemptIds.every((id, index) =>
    list.children[index].firstElementChild?.dataset.attemptId === String(id))) return;
  list.innerHTML = '';
  for (const id of attemptIds) {
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.className = 'agent-row';
    btn.dataset.attemptId = String(id);
    btn.innerHTML = '<span><span class="dot"></span><span class="task-label"><span class="name"></span>'
      + '<span class="task-assignee" hidden></span></span></span><span class="status"></span>';
    btn.onclick = () => selectStage(id, true);
    li.appendChild(btn);
    list.appendChild(li);
  }
}

// Scroll the timeline only; scrollIntoView would also move the page.
function revealTimelineRow(row) {
  if (!row) return;
  const list = document.getElementById('agent-list');
  const top = list.getBoundingClientRect().top + list.clientTop;
  const bounds = row.getBoundingClientRect();
  if (bounds.top < top) list.scrollTop += bounds.top - top;
  else if (bounds.bottom > top + list.clientHeight) {
    list.scrollTop += bounds.bottom - top - list.clientHeight;
  }
}

// Attached once: the rows are rebuilt when the team grows, the list isn't.
document.getElementById('agent-list').addEventListener('keydown', (e) => {
  if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
  const rows = Array.from(e.currentTarget.querySelectorAll('.agent-row:not(:disabled)'));
  if (!rows.length) return;
  e.preventDefault();
  const idx = rows.indexOf(document.activeElement);
  const next = e.key === 'ArrowDown' ? Math.min(idx + 1, rows.length - 1) : Math.max(idx - 1, 0);
  rows[next].focus({preventScroll: true});
  revealTimelineRow(rows[next]);
});

function showAssignee(element, stage) {
  const agent = stage?.agent;
  element.textContent = agent ? (agent.name && agent.name !== agent.role
    ? agent.name + ' · ' + agent.role : agent.role)
    : stage?.executor === 'orchestrator' ? 'Orchestrator' : '';
  element.hidden = !element.textContent;
}

function stageStatus(stage) {
  if (stage.impact === 'superseded') return 'Failed · superseded';
  if (stage.status === 'waiting') return 'Needs decision';
  if (stage.status === 'deferred') return 'Deferred · not run';
  if (stage.status === 'not_run') return 'Not run';
  if (stage.executor === 'orchestrator' && /^Integration QA(?: retest(?: [0-9]+)?)?$/.test(stage.name)
      && stage.status === 'done') return 'Passed';
  return stage.status;
}

function renderList() {
  const rows = document.getElementById('agent-list').children;
  for (const [index, stage] of stages.entries()) {
    const row = rows[index]?.firstElementChild;
    if (!row) continue;
    showAssignee(row.querySelector('.task-assignee'), stage);
    row.querySelector('.name').textContent = stage.name;
    row.querySelector('.dot').textContent = statusGlyph(stage.status);
    row.querySelector('.status').textContent = stageStatus(stage);
    const presentation = stage.impact === 'superseded' ? 'superseded' : stage.status;
    row.className = 'agent-row status-' + presentation + (stage.attempt_id === selected ? ' selected' : '');
    row.disabled = stage.status === 'pending';
    row.setAttribute('aria-current', stage.attempt_id === selected ? 'true' : 'false');
  }
}

function selectStage(attemptId, manual) {
  selected = attemptId;
  if (manual) {
    following = false;
    document.getElementById('follow-checkbox').checked = false;
  }
  renderList();
  renderDetail();
}

function renderDetail() {
  const stage = stages.find(s => s.attempt_id === selected);
  document.getElementById('detail-title').textContent =
    stage ? `${stage.name} · ${stageStatus(stage)}` : 'Select a task';
  showAssignee(document.getElementById('detail-assignee'), stage);
  const hasOutput = stage && stage.output !== null && stage.output !== undefined;
  document.getElementById('copy-btn').style.display = hasOutput ? 'inline-block' : 'none';
  const raw = hasOutput ? stage.output : '(no output yet)';
  if (lastRenderedKey === selected && lastRenderedOutput === raw) return;
  lastRenderedKey = selected;
  lastRenderedOutput = raw;
  const panel = document.getElementById('detail-output');
  // stage.html is built and escaped by the server (team_agents/markdown.py).
  if (hasOutput) panel.innerHTML = stage.html; else panel.textContent = raw;
}

function autoFollow() {
  if (!following) return;
  const runningStage = stages.find(s => s.status === 'running');
  const target = runningStage
    ? runningStage.attempt_id
    : [...stages].reverse().find(s => s.status !== 'pending')?.attempt_id;
  if (target && target !== selected) {
    selected = target;
    renderList();
    renderDetail();
    revealTimelineRow(document.querySelector('#agent-list .agent-row.selected'));
  }
}

function appendLog(newLines) {
  if (!newLines.length) return;
  const pre = document.getElementById('log');
  const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 4;
  pre.textContent += (pre.textContent ? '\\n' : '') + newLines.join('\\n');
  document.getElementById('log-summary').textContent = 'Activity log \\u2014 ' + newLines[newLines.length - 1];
  if (atBottom) pre.scrollTop = pre.scrollHeight;
}

document.getElementById('copy-btn').onclick = () => {
  navigator.clipboard.writeText(document.getElementById('detail-output').innerText);
};
document.getElementById('follow-checkbox').onchange = (e) => {
  following = e.target.checked;
  if (following) autoFollow();
};

let displayedSegment;
let pollTimer;
async function poll() {
  clearTimeout(pollTimer);
  const previousRunId = runId;  // renderRunBar rewrites runId from the fresh state
  let state;
  try {
    const res = await fetch('/state');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    state = await res.json();
  } catch {
    // H4: one failed poll must never freeze the page on "Running."
    pollFailures += 1;
    if (pollFailures >= 3) {
      document.getElementById('run-status').textContent =
        'Lost connection to the server. Retrying\\u2026 the run keeps going without this page.';
    }
    pollTimer = setTimeout(poll, Math.min(1000 * pollFailures, 10000));
    return;
  }
  pollFailures = 0;
  if (displayedSegment !== state.segment_id) {
    if (displayedSegment) resetRunView();
    displayedSegment = state.segment_id;
  }
  stages = state.stages.map((stage, index) => ({...stage, attempt_id: stage.attempt_id ?? index + 1}));
  ensureRows(stages.map(s => s.attempt_id));
  renderList();
  autoFollow();
  renderDetail();
  if (state.log.length > lastLogLength) {
    appendLog(state.log.slice(lastLogLength));
    lastLogLength = state.log.length;
  }
  renderGate(state);
  renderRunBar(state);
  renderWorkboard(state.workboard || []);
  if (!state.done) {
    startButton().disabled = true;
    pollTimer = setTimeout(poll, 1000);
  }
  else {
    if (!state.run_id && previousRunId) {
      // The run we were watching is gone from memory: the server restarted.
      document.getElementById('run-status').textContent =
        'This run is no longer available (the server restarted). An interrupted feature-crew run '
        + 'can be resumed from Previous projects.';
    }
    startButton().disabled = false;
    if (workspaceView === 'history') loadHistory();
    if (state.outcome === 'waiting') pollTimer = setTimeout(poll, 2500);
  }
}

function renderWorkboard(items) {
  const list = document.getElementById('workboard-list');
  document.getElementById('workboard-empty').hidden = Boolean(items.length);
  document.getElementById('workboard-count').textContent = items.length ? '(' + items.length + ')' : '';
  list.replaceChildren();
  for (const item of items) {
    const row = document.createElement('li');
    const title = document.createElement('strong');
    title.textContent = (item.kind === 'check' ? 'Check ' : 'Request ') + item.id;
    const parties = document.createElement('div');
    parties.textContent = (item.kind === 'check' ? 'Host: ' : 'Requester: ') + item.requester
      + ' \\u2192 Owner: ' + item.owner + ' \\u00b7 ' + item.text;
    const lifecycle = document.createElement('div');
    lifecycle.textContent = 'Lifecycle: ' + item.lifecycle
      .map(step => step.status + ' (' + step.revision + ')').join(' \\u2192 ');
    row.append(title, parties, lifecycle);
    if (item.owner_task && item.verify_task) {
      const tasks = document.createElement('div');
      tasks.textContent = 'Work: ' + item.owner_task + ' · Verification: ' + item.verify_task;
      row.append(tasks);
    }
    list.appendChild(row);
  }
}

function resetRunView() {
  renderWorkboard([]);
  stages = [];
  selected = null;
  pendingId = null;
  lastLogLength = 0;
  lastRenderedKey = null;
  lastRenderedOutput = null;
  undownloadedResults = false;
  document.getElementById('agent-list').replaceChildren();
  document.getElementById('run-results').hidden = true;
  showRunView('timeline');
  document.getElementById('log').textContent = '';
}

function projectBriefURL(id) {
  return '/runs/' + encodeURIComponent(id) + '/brief';
}

async function loadHistory() {
  const list = document.getElementById('history-list');
  try {
    const response = await fetch('/history', {cache: 'no-store'});
    if (!response.ok) throw new Error('History unavailable');
    const {projects} = await response.json();
    list.replaceChildren();
    if (!projects.length) {
      const item = document.createElement('li');
      item.textContent = 'No saved projects yet.';
      list.appendChild(item);
    }
    for (const project of projects) {
      const item = document.createElement('li');
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = 'Run again';
      retry.disabled = project.status === 'running' || project.status === 'started';
      retry.onclick = () => retryProject(project, retry);
      const name = project.brief.trim().replace(/\\s+/g, ' ');
      // Settings badges: what a retry would reuse, visible before it spends money.
      const badges = [project.workflow === 'feature-crews' ? 'Feature crews' : 'Release'];
      if (project.autonomous) badges.push('Autonomous');
      if (project.auto_retry) badges.push('Auto-retry');
      if (project.example) badges.push('Example: ' + project.example);
      if (project.output_root) badges.push('Outputs: ' + project.output_root);
      const title = document.createElement('strong');
      title.className = 'history-title';
      title.textContent = name.length > 110 ? name.slice(0, 110) + '…' : name;
      const description = document.createElement('p');
      description.className = 'workspace-meta';
      description.textContent = [project.status === 'waiting' ? 'Waiting for your decision' : project.status,
        ...badges, new Date(project.created_at).toLocaleString()].join(' · ');
      const actions = document.createElement('div');
      actions.className = 'history-actions';
      item.append(title, description, actions);
      if (project.status === 'waiting') {
        const viewInbox = document.createElement('a');
        viewInbox.href = '#decisions';
        viewInbox.textContent = 'Open Decision inbox';
        actions.append(viewInbox);
      } else {
        actions.append(retry);
      }
      if (project.recoverable) {
        const recover = document.createElement('button');
        recover.type = 'button';
        recover.textContent = 'Recover from saved work';
        recover.title = 'Create a linked run using matching saved replies. The original stays unchanged.';
        recover.onclick = () => retryProject(project, recover, true);
        actions.append(recover);
      }
      if (project.resumable) {
        const resume = document.createElement('button');
        resume.type = 'button';
        resume.textContent = 'Resume';
        resume.title = 'Continue this run under the same run ID. Completed steps are '
          + 'reused; unfinished steps and all integration QA run again.';
        resume.onclick = () => resumeProject(project, resume);
        actions.append(resume);
        const resumeWithDecision = document.createElement('button');
        resumeWithDecision.type = 'button';
        resumeWithDecision.textContent = 'Resume with decision';
        resumeWithDecision.title = 'Give reconciliation one implementation decision for this attempt.';
        resumeWithDecision.onclick = () => {
          const decision = window.prompt('Decision for this attempt (keep the original scope and checks):');
          if (decision?.trim()) resumeProject(project, resumeWithDecision, decision.trim());
        };
        actions.append(resumeWithDecision);
      }
      const viewBrief = document.createElement('a');
      viewBrief.href = projectBriefURL(project.id);
      viewBrief.target = '_blank';
      viewBrief.rel = 'noopener';
      viewBrief.textContent = 'View brief (new tab)';
      actions.append(viewBrief);
      if (project.workflow === 'feature-crews') {
        const saveTemplate = document.createElement('button');
        saveTemplate.type = 'button';
        saveTemplate.textContent = 'Save as template';
        saveTemplate.onclick = async () => {
          const name = window.prompt('Template name');
          if (!name?.trim()) return;
          const feedback = document.getElementById('history-feedback');
          try {
            const response = await fetch('/templates', {method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({run_id: project.id, name: name.trim()})});
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'Could not save the template.');
            feedback.textContent = 'Template saved. Choose it in New project.';
            refreshTemplates();
          } catch (error) {
            feedback.textContent = error.message;
          }
        };
        actions.append(saveTemplate);
        const viewHandoffs = document.createElement('a');
        viewHandoffs.href = '/runs/' + encodeURIComponent(project.id) + '/handoffs';
        viewHandoffs.target = '_blank';
        viewHandoffs.rel = 'noopener';
        viewHandoffs.textContent = 'View crew handoffs (new tab)';
        actions.append(viewHandoffs);
      }
      if (project.patch_url) {
        const patch = document.createElement('a');
        patch.href = project.patch_url;
        patch.textContent = 'Download draft patch';
        actions.append(patch);
      }
      if (project.download_url) {
        const download = document.createElement('a');
        download.href = project.download_url;
        download.textContent = project.verification === 'PASS' ? ' Download (checks passed)' : ' Download draft';
        download.title = project.verification_scope || 'See verification.json for the checks and scope.';
        actions.append(download);
      }
      list.appendChild(item);
    }
  } catch {
    list.textContent = 'Could not load local project history.';
  }
}

async function retryProject(project, button, recover = false) {
  const label = recover ? 'Recover from saved work' : 'Run again';
  // A retry spends money with the old settings, so confirm with them shown
  // first; the second click starts it (keeping the link to this project).
  if (!button.dataset.confirming) {
    const resultsAtRisk = undownloadedResults
      ? ' This replaces the current results; download them first if you want them.'
      : '';
    button.textContent = (recover
      ? 'Confirm: each recovery can use up to the original run’s remaining model calls.'
      : 'Confirm: start a new run with these settings?') + resultsAtRisk;
    button.dataset.confirming = '1';
    setTimeout(() => {
      if (button.dataset.confirming) {
        button.dataset.confirming = '';
        button.textContent = label;
      }
    }, 8000);
    return;
  }
  button.dataset.confirming = '';
  button.textContent = label;
  button.disabled = true;
  try {
    const response = await fetch(recover ? '/recover' : '/retry', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run_id: project.id})});
    const body = await response.json();
    if (!body.ok) throw new Error(body.error || (recover ? 'Could not recover this project.' : 'Could not retry this project.'));
    resetRunView();
    openCurrentRun();
    poll();
  } catch (error) {
    button.disabled = false;
    document.getElementById('history-feedback').textContent = error.message;
  }
}

async function resumeProject(project, button, reconciliationNote = "") {
  button.disabled = true;
  try {
    const response = await fetch('/resume', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({run_id: project.id, reconciliation_note: reconciliationNote})});
    const body = await response.json();
    if (!body.ok) throw new Error(body.error || 'Could not resume this project.');
    resetRunView();
    openCurrentRun();
    poll();
  } catch (error) {
    button.disabled = false;
    document.getElementById('history-feedback').textContent = error.message;
  }
}

async function attachIfRunning(attempt = 0) {
  let state;
  try {
    const res = await fetch('/state');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    state = await res.json();
  } catch {
    if (attempt < 5) setTimeout(() => attachIfRunning(attempt + 1), 1000 * (attempt + 1));
    return;
  }
  if (state.run_id) {
    if (!location.hash && (!state.done || state.outcome === 'waiting')
        && !document.getElementById('start').contains(document.activeElement)) {
      showWorkspace('current-run');
    }
    poll();
  }
}

let inboxSnapshot = '';
function adviserControls(question, answer) {
  const panel = document.createElement('div');
  panel.className = 'decision-adviser';
  const suggest = document.createElement('button');
  suggest.type = 'button';
  suggest.textContent = 'Ask adviser';
  suggest.title = 'Draft a reply you can edit. Nothing is submitted.';
  const status = document.createElement('p');
  status.setAttribute('role', 'status');
  const preview = document.createElement('div');
  preview.hidden = true;
  const reason = document.createElement('p');
  const choice = document.createElement('p');
  const draft = document.createElement('pre');
  const use = document.createElement('button');
  use.type = 'button';
  use.textContent = 'Use draft';
  use.onclick = () => {
    if (answer.value.trim() && !window.confirm('Replace the text you entered with this draft?')) return;
    answer.value = draft.textContent;
    answer.focus();
  };
  preview.append(reason, choice, draft, use);
  panel.append(suggest, status, preview);
  suggest.onclick = async () => {
    suggest.disabled = true;
    status.textContent = 'Adviser is drafting…';
    try {
      const response = await fetch('/decisions/suggest', {method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({run_id: question.run_id, question_id: question.id})});
      const result = await response.json();
      if (!result.ok) throw new Error(result.error || 'Could not draft a reply.');
      reason.textContent = result.advice.label + ': ' + result.advice.reason;
      choice.hidden = !result.advice.owner_choice;
      choice.textContent = result.advice.owner_choice ? 'Your choice: ' + result.advice.owner_choice : '';
      draft.textContent = result.advice.draft;
      preview.hidden = false;
      status.textContent = 'Draft only. Review it before sending.';
    } catch (error) {
      status.textContent = error.message;
      suggest.disabled = false;
    }
  };
  return panel;
}

async function updateInbox() {
  try {
    const response = await fetch('/decisions', {cache: 'no-store'});
    if (!response.ok) throw new Error();
    const {questions} = await response.json();
    document.getElementById('decision-count').textContent = questions.length
      ? questions.length + (questions.length === 1 ? ' decision' : ' decisions')
      : 'No pending questions';
    const badge = document.getElementById('inbox-nav-count');
    badge.hidden = !questions.length;
    badge.textContent = String(questions.length);
    badge.setAttribute('aria-label', questions.length + ' pending decisions');
    const signature = JSON.stringify(questions);
    if (signature === inboxSnapshot) return;
    const list = document.getElementById('decision-list');
    // Don't interrupt typing when another crew posts a new question.
    if (list.contains(document.activeElement) && document.activeElement.tagName === 'TEXTAREA') return;
    inboxSnapshot = signature;
    list.replaceChildren();
    for (const q of questions) {
      const form = document.createElement('form');
      form.className = 'decision-question';
      const heading = document.createElement('h3');
      heading.textContent = q.project;
      form.append(heading);
      const blocked = document.createElement('p');
      blocked.textContent = 'Affected crews: ' + q.details.blocked_features.join(', ');
      form.append(blocked);
      const issues = document.createElement('ul');
      for (const [crew, reasons] of Object.entries(q.details.issues)) {
        for (const reason of reasons) {
          const item = document.createElement('li');
          item.textContent = crew + ': ' + reason;
          issues.append(item);
        }
      }
      form.append(issues);
      const button = document.createElement('button');
      let answer;
      if (!q.answered) {
        const label = document.createElement('label');
        label.textContent = 'Your decision';
        answer = document.createElement('textarea');
        answer.required = true;
        answer.maxLength = 4000;
        label.append(answer);
        form.append(label, adviserControls(q, answer));
        button.textContent = 'Send decision';
      } else {
        button.textContent = 'Continue with saved decision';
      }
      form.append(button);
      if (q.can_return) {
        const returnToCrews = document.createElement('button');
        returnToCrews.type = 'button';
        returnToCrews.textContent = 'Return to crews';
        returnToCrews.title = 'Re-review older questions without sending an answer or starting over.';
        returnToCrews.onclick = async () => {
          returnToCrews.disabled = true;
          try {
            const r = await fetch('/decisions/return-to-crews', {method: 'POST',
              headers: {'Content-Type': 'application/json'}, body: JSON.stringify({run_id: q.run_id})});
            const result = await r.json();
            if (!result.ok) throw new Error(result.error || 'Could not re-review the questions.');
            resetRunView();
            openCurrentRun();
            poll();
          } catch (error) {
            returnToCrews.disabled = false;
            document.getElementById('decision-feedback').textContent = error.message;
          }
        };
        form.append(returnToCrews);
      }
      const stop = document.createElement('button');
      stop.type = 'button';
      stop.textContent = 'Stop project';
      stop.onclick = async () => {
        if (!window.confirm('Stop this project? Completed work is kept, but it cannot resume.')) return;
        try {
          const r = await fetch('/stop', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({run_id: q.run_id})});
          if (!r.ok) throw new Error();
          updateInbox();
        } catch {
          document.getElementById('decision-feedback').textContent = 'Could not stop this project.';
        }
      };
      form.append(stop);
      form.addEventListener('submit', async (event) => {
        event.preventDefault();
        button.disabled = true;
        const feedback = document.getElementById('decision-feedback');
        try {
          const r = await fetch('/decisions/' + (q.answered ? 'continue' : 'answer'), {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({run_id: q.run_id, question_id: q.id, answer: answer?.value})
          });
          const result = await r.json();
          if (!result.ok) throw new Error(result.error || 'Could not save the decision.');
          feedback.textContent = result.resumed ? 'Decision saved. The run is continuing.'
            : 'Decision saved. Work already in flight can finish. If another project is running, '
              + 'return here to continue once it finishes.';
          answer?.blur();
          inboxSnapshot = '';
          await updateInbox();
          if (result.resumed) poll();
          else attachIfRunning();
        } catch (error) {
          feedback.textContent = error.message;
          button.disabled = false;
        }
      });
      list.append(form);
    }
  } catch {
    document.getElementById('decision-count').textContent = 'Inbox unavailable';
  }
}
showWorkspace(location.hash.slice(1));
attachIfRunning();
if (workspaceView !== 'decisions') updateInbox();
setInterval(updateInbox, 4000);
</script>
"""


@app.route("/")
def index():
    titles = {"loan-browser-pilot": "Fictional lending web app (browser checks)",
              "loan-crew-pilot": "Fictional loan CLI (with checks)",
              "loan-submission": "Loan submission", "reading-list": "Reading list"}
    examples = {name: {"title": titles.get(name, name.replace("-", " ").title()),
                       "brief": load_brief(name),
                       "has_checks": name == "loan-browser-pilot" or load_integration_checks(name) is not None}
                for name in EXAMPLES}
    return render_template_string(PAGE, revision=REVISION, repo=GITHUB_REPO, examples=examples,
                                  github_configured=webhook_config(os.environ) is not None,
                                  slack_configured=slack_config(os.environ) is not None)


@app.get("/samples/<example>/checks.json")
def sample_checks(example):
    checks = load_integration_checks(example) if example in EXAMPLES else None
    if checks is None:
        return jsonify(error="No independent checks are bundled with that sample."), 404
    response = jsonify(checks)
    response.headers["Content-Disposition"] = f'attachment; filename="{example}-checks.json"'
    return response


@app.route("/start", methods=["POST"])
def start():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(ok=False, error="Enter a project brief first."), 400
    workflow = body.get("workflow", "release")
    if workflow not in ("release", "feature-crews"):
        return jsonify(ok=False, error="Choose a valid workflow."), 400
    example = body.get("example") or None
    goal = body.get("goal", "")
    if example is not None:
        if (workflow != "feature-crews" or not isinstance(example, str) or example not in EXAMPLES
                or not isinstance(goal, str) or goal.strip()):
            return jsonify(ok=False, error="Choose a valid feature-crew example or enter a brief, not both."), 400
        goal = load_brief(example)
    if not isinstance(goal, str) or not goal.strip():
        return jsonify(ok=False, error="Enter a project brief first."), 400
    integration_checks = body.get("integration_checks")
    repo = body.get("repo")
    snapshot = None
    if repo is not None:
        if (workflow != "feature-crews" or example or integration_checks is not None
                or not isinstance(repo, dict) or set(repo) - {"issue_number"} != {"url", "commit", "paths"}):
            return jsonify(ok=False, error="Repository mode needs a custom brief without runnable checks."), 400
        live = run_state["io"]
        if live is not None and not live.done:
            return jsonify(ok=False, error="A project is already running."), 409
        try:
            issue = repo.get("issue_number")
            if issue is not None:
                config = webhook_config(os.environ)
                if (config is None or type(issue) is not int or issue <= 0
                        or not isinstance(repo["url"], str)
                        or repo["url"].rstrip("/").casefold() != "https://github.com/" + config[0]
                        or not github_task_queue().contains(config[0], issue)):
                    return jsonify(ok=False, error="Choose an issue from this project's signed GitHub queue."), 400
            snapshot = load_public_snapshot(repo["url"], repo["commit"], repo["paths"])
            if issue is not None:
                snapshot["issue_number"] = issue
        except RepoInputError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        except (OSError, sqlite3.Error, ValueError):
            return jsonify(ok=False, error="Could not verify the repository or queued issue."), 503
    if integration_checks is not None:
        if workflow != "feature-crews" or example:
            return jsonify(ok=False, error="Supply integration checks only with a custom Feature Crews brief."), 400
        try:
            if len(json.dumps(integration_checks).encode()) > 256 * 1024:
                raise ValueError("Integration checks exceed 256 KiB.")
            IntegrationSuite(integration_checks)
        except ValueError as exc:
            return jsonify(ok=False, error=f"Invalid integration checks: {exc}"), 400
    output_dir = body.get("output_dir")
    if output_dir is not None and not isinstance(output_dir, str):
        return jsonify(ok=False, error="output_dir must be a string"), 400
    output_dir = (output_dir or "").strip() or None
    if workflow == "feature-crews" and output_dir:
        return jsonify(ok=False, error="Feature crews return an in-memory preview only."), 400
    started, error = start_run(goal, autonomous=bool(body.get("autonomous")), output_dir=output_dir,
                               keep_retrying=workflow == "release" and bool(body.get("keep_retrying", True)),
                               record=True, workflow=workflow, example=example,
                               integration_checks=integration_checks, repo_snapshot=snapshot)
    return jsonify(ok=started, error=error), (200 if started else 409)


def github_task_queue():
    return GithubTaskQueue(project_history.path.parent / "github_tasks.sqlite3")


@app.post("/connectors/github/webhook")
def github_webhook():
    config = webhook_config(os.environ)
    if config is None:
        return jsonify(error="Not found."), 404
    if request.content_length is None or request.content_length > MAX_WEBHOOK_BODY:
        return jsonify(error="Invalid webhook length."), 413
    body = request.stream.read(MAX_WEBHOOK_BODY + 1)
    if len(body) > MAX_WEBHOOK_BODY:
        return jsonify(error="Webhook body too large."), 413
    try:
        task = validate_delivery(body, request.headers, config)
    except DeliveryRejected:
        return jsonify(error="GitHub delivery rejected."), 401
    if task is None:
        return jsonify(queued=False), 202
    try:
        inserted = github_task_queue().enqueue(task)
    except (OSError, sqlite3.Error, ValueError):
        return jsonify(error="Could not retain the GitHub task."), 503
    return jsonify(queued=inserted), 202


@app.get("/connectors/github/tasks")
def github_tasks():
    config = webhook_config(os.environ)
    try:
        items = github_task_queue().recent(config[0]) if config is not None else []
    except (OSError, sqlite3.Error, ValueError):
        return jsonify(error="Could not load GitHub tasks."), 503
    return jsonify(enabled=config is not None, tasks=items), 200, {"Cache-Control": "no-store"}


@app.route("/templates", methods=["GET", "POST"])
def templates():
    if request.method == "GET":
        try:
            return jsonify(templates=project_history.templates()), 200, {"Cache-Control": "no-store"}
        except (OSError, sqlite3.Error):
            return jsonify(error="Could not load project templates."), 503
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="Choose a saved project and a template name."), 400
    name, run_id = body.get("name"), body.get("run_id")
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 80
            or any(ord(c) < 32 for c in name)):
        return jsonify(error="Enter a template name of 1 to 80 characters."), 400
    try:
        run_key(run_id)
        template_id = project_history.save_template(run_id, name.strip())
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except (OSError, sqlite3.Error):
        return jsonify(error="Could not save the template."), 503
    return jsonify(id=template_id), 201


@app.get("/templates/<uuid:template_id>")
def get_template(template_id):
    try:
        template = project_history.template(template_id)
    except (OSError, sqlite3.Error, ValueError):
        return jsonify(error="Could not load this template."), 503
    if template is None:
        return jsonify(error="Template not found."), 404
    return jsonify(template), 200, {"Cache-Control": "no-store"}


@app.route("/history")
def history():
    try:
        projects = project_history.recent()
    except (OSError, sqlite3.Error):
        return jsonify(error="Could not load local project history."), 503
    current = run_state["io"]
    for project in projects:
        project.pop("integration_checks", None)
        project["resumable"] = False
        project["recoverable"] = False
        is_current = current is not None and current.run_id == project["id"]
        if project["status"] in INTERRUPTED_STATUSES:
            if not is_current:
                project["status"] = "interrupted"
            elif current.done:
                project["status"] = current.outcome
        project["download_url"] = None
        if project["status"] in {"completed", "failed", "interrupted"}:
            try:
                retained = candidate_store().load(project["id"])
                if (project["workflow"] == "feature-crews" and not retained
                        and project["status"] in {"failed", "interrupted"}
                        and (not is_current or current.done)):
                    checkpoint = run_checkpoint(project["id"])
                    project["resumable"] = (checkpoint.saved() > 0 and checkpoint.has_budget()
                                            and not run_lease(project["id"]).held_elsewhere())
                if retained and project["status"] != "interrupted":
                    project["recoverable"] = _can_recover(project, retained)
                    project.update(download_url=f"/runs/{project['id']}/download",
                                   verification=retained["evidence"]["verdict"],
                                   verification_scope=retained["evidence"].get("scope", ""))
                    if project_history.repo_input(project["id"]):
                        project["patch_url"] = f"/runs/{project['id']}/patch"
            except (OSError, sqlite3.Error, ValueError):
                project["artifact_error"] = "Saved candidate is unavailable or failed its integrity check."
    return jsonify(projects=projects)


PROJECT_BRIEF_PAGE = """
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Project brief | Agentic Dev Team</title>
<link rel="stylesheet" href="{{ url_for('static', filename='app.css') }}">
</head>
<body>
<main class="project-brief-page">
  <h1>Project brief</h1>
  <p>Original instructions for this run. Read-only.</p>
  <div class="project-brief-text">{{ brief }}</div>
</main>
</body>
</html>
"""


@app.get("/runs/<uuid:run_id>/brief")
def project_brief(run_id):
    current = run_state["io"]
    if current is not None and current.run_id == str(run_id):
        brief = current.goal
    else:
        try:
            saved = project_history.get(run_id)
        except (OSError, sqlite3.Error):
            return "Could not load the project brief.", 503
        if saved is None:
            return "Project brief not found.", 404
        brief = saved["brief"]
    return render_template_string(PROJECT_BRIEF_PAGE, brief=brief), 200, {
        "Cache-Control": "no-store",
    }


HANDOFF_HISTORY_PAGE = """
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Crew handoffs | Agentic Dev Team</title>
<link rel="stylesheet" href="{{ url_for('static', filename='app.css') }}">
</head>
<body>
<main class="project-brief-page">
  <h1>Crew handoffs</h1>
  <p>Saved handoff transitions for this run. A verified handoff is not a release check.</p>
  {% for item in items %}
  <section>
    <h2>{{ item.requester }} → {{ item.owner }}</h2>
    <p>{{ item.text }}</p>
    {% if item.owner_task and item.verify_task %}
    <p>Work: {{ item.owner_task }} · Verification: {{ item.verify_task }}</p>
    {% endif %}
    <p>{{ item.lifecycle | map(attribute='status') | join(' → ') }}</p>
    <ol>
    {% for step in item.lifecycle %}<li>{{ step.status }} ({{ step.revision }})</li>{% endfor %}
    </ol>
  </section>
  {% else %}
  <p>No durable crew handoffs were recorded for this run.</p>
  {% endfor %}
</main>
</body>
</html>
"""


@app.get("/runs/<uuid:run_id>/handoffs")
def project_handoffs(run_id):
    try:
        saved = project_history.get(run_id)
        if not saved or saved["workflow"] != "feature-crews":
            return "Feature-crew run not found.", 404
        view = WebIO()
        view.restore_handoffs(run_checkpoint(str(run_id)))
    except (OSError, sqlite3.Error, CheckpointError):
        return "Could not load saved crew handoffs.", 503
    return render_template_string(HANDOFF_HISTORY_PAGE, items=view.workboard.values()), 200, {
        "Cache-Control": "no-store",
    }


@app.route("/retry", methods=["POST"])
def retry_project():
    body = request.get_json(silent=True)
    run_id = body.get("run_id") if isinstance(body, dict) else None
    if not isinstance(run_id, str):
        return jsonify(ok=False, error="Choose a previous project to retry."), 400
    try:
        old = project_history.get(run_id)
    except (OSError, sqlite3.Error):
        return jsonify(ok=False, error="Could not load local project history."), 503
    if old is None:
        return jsonify(ok=False, error="That project was not found."), 404
    try:
        snapshot = project_history.repo_input(run_id)
    except (OSError, sqlite3.Error, ValueError):
        return jsonify(ok=False, error="Could not load the saved repository snapshot."), 503
    started, error = start_run(old["brief"], autonomous=old["autonomous"],
                               output_dir=old["output_root"] or None,
                               keep_retrying=old["auto_retry"], record=True, parent_id=run_id,
                               workflow=old["workflow"], example=old["example"],
                               integration_checks=old["integration_checks"], repo_snapshot=snapshot)
    return jsonify(ok=started, error=error), (200 if started else 409)


def _recovery_retries_stage(label):
    action = label.partition(": ")[2]
    return any(action == name or action.startswith(name + " ") for name in (
        "integration repair", "answer repair requests", "recheck repair requests",
    ))


def _can_recover(project, retained):
    if (project["status"] != "failed" or project["workflow"] != "feature-crews"
            or not retained or retained["evidence"].get("verdict") not in {"CHANGES_REQUIRED", "NOT_RUN"}
            or retained["evidence"].get("candidate_digest") != retained["candidate_digest"]):
        return False
    run_id = project["id"]
    checkpoint = run_checkpoint(run_id)
    return (checkpoint.saved() > 0 and checkpoint.has_budget()
            and not run_lease(run_id).held_elsewhere()
            and not project_history.decisions(run_id))


@app.post("/recover")
def recover_project():
    body = request.get_json(silent=True)
    run_id = body.get("run_id") if isinstance(body, dict) else None
    try:
        run_key(run_id)
    except CheckpointError:
        return jsonify(ok=False, error="Choose an archived failed project to recover."), 400
    try:
        old = project_history.get(run_id)
        if not old:
            return jsonify(ok=False, error="That project was not found."), 404
        retained = candidate_store().load(run_id)
        if not _can_recover(old, retained):
            return jsonify(ok=False, error="Recovery requires a failed Feature Crews candidate, reusable "
                           "replies, remaining budget, and no prior Inbox decisions."), 409
        run_checkpoint(run_id).verify()
        snapshot = project_history.repo_input(run_id)
    except (OSError, sqlite3.Error, ValueError):
        return jsonify(ok=False, error="The saved candidate or checkpoint could not be verified."), 422
    started, error = start_run(old["brief"], autonomous=old["autonomous"], workflow=old["workflow"],
                               example=old["example"], record=True, parent_id=run_id,
                               keep_retrying=old["auto_retry"], integration_checks=old["integration_checks"],
                               repo_snapshot=snapshot, recover_replies=True)
    return jsonify(ok=started, error=error), (200 if started else 409)


@app.route("/resume", methods=["POST"])
def resume_project():
    """Continue a failed or interrupted feature-crew run under the same run ID. The host
    checks the ID, its history row and its checkpoint before any model call."""
    body = request.get_json(silent=True)
    run_id = body.get("run_id") if isinstance(body, dict) else None
    note = body.get("reconciliation_note", "") if isinstance(body, dict) else ""
    if not isinstance(note, str) or len(note) > 4000 or "\x00" in note:
        return jsonify(ok=False, error="Enter a reconciliation decision of at most 4,000 characters."), 400
    try:
        run_key(run_id)
    except CheckpointError:
        return jsonify(ok=False, error="Choose a failed or interrupted project to resume."), 400
    try:
        old = project_history.get(run_id)
    except (OSError, sqlite3.Error):
        return jsonify(ok=False, error="Could not load local project history."), 503
    if old is None:
        return jsonify(ok=False, error="That project was not found."), 404
    if old["status"] == "waiting":
        return jsonify(ok=False, error="Answer or continue this run in the Decision inbox."), 409
    current = run_state["io"]
    if (old["workflow"] != "feature-crews" or old["status"] not in RESUMABLE_STATUSES
            or (current is not None and not current.done)):
        return jsonify(ok=False, error="Only an idle server can resume a failed or interrupted Feature Crews run. "
                                       "Stopped, rejected, and completed runs cannot resume."), 409
    try:
        checkpoint = run_checkpoint(run_id)
        saved = checkpoint.verify()
        remaining = checkpoint.has_budget()
        retained = candidate_store().load(run_id)
    except (OSError, ValueError):  # CheckpointError is a ValueError
        return jsonify(ok=False, error="This run's checkpoint failed its integrity check. "
                                       "Nothing was resumed; use Run again to start fresh."), 422
    if not saved or retained is not None:
        return jsonify(ok=False, error="This run has no resumable checkpoint or already saved a final candidate. "
                                       "Use Run again to start a new attempt."), 409
    if not remaining:
        return jsonify(ok=False, error="This run used its model-call budget. Use Run again for a fresh run."), 409
    started, error = start_run(old["brief"], autonomous=old["autonomous"], record=True,
                               workflow="feature-crews", example=old["example"], resume_id=run_id,
                               reconciliation_note=note.strip(), integration_checks=old["integration_checks"])
    return jsonify(ok=started, error=error), (200 if started else 409)


def slack_decisions(config):
    return SlackDecisions(project_history.path.parent / "slack_decisions.sqlite3", config)


def notify_slack_decision(config, run_id, question_id, questions, emit):
    try:
        if slack_decisions(config).notify(run_id, question_id, questions):
            emit("Product question sent to the configured Slack owner's DM.")
    except (SlackUnavailable, OSError, ValueError, sqlite3.Error):
        emit("Slack delivery was not confirmed. The question remains in the Decision Inbox.")


@app.post("/connectors/slack/answer")
def slack_answer():
    config = slack_config(os.environ)
    if config is None:
        return jsonify(error="Not found."), 404
    if request.content_length is None or request.content_length > MAX_SLACK_FORM:
        return jsonify(error="Invalid callback length."), 413
    raw = request.stream.read(MAX_SLACK_FORM + 1)
    try:
        ref, channel, answer = validate_reply(raw, request.headers, config)
    except SlackRejected:
        return jsonify(error="Slack callback rejected."), 401
    try:
        action = slack_decisions(config).resolve(ref, channel)
        if not action or not project_history.answer_decision(*action, answer):
            return jsonify(response_type="ephemeral", text="That decision is already closed or unavailable.")
    except (SlackUnavailable, OSError, ValueError, sqlite3.Error):
        return jsonify(response_type="ephemeral", text="Could not save the decision. Check the Decision Inbox.")
    # Acknowledge within Slack's request window; this cannot bypass run-state checks.
    def continue_in_background():
        try:
            continue_waiting(action[0])
        except (OSError, ValueError, sqlite3.Error):
            pass  # Answer is durable; the Decision Inbox still offers Continue.

    threading.Thread(target=continue_in_background, daemon=True).start()
    return jsonify(response_type="ephemeral", text="Decision saved in the Dev Team Inbox. "
                   "If the run does not resume, open the Inbox and select Continue.")


@app.get("/decisions")
def decisions():
    try:
        rows = project_history.decisions()
    except (OSError, sqlite3.Error):
        return jsonify(error="Could not load the decision inbox."), 503
    visible = []
    last_question = {q["run_id"]: q["id"] for q in rows}
    for q in rows:
        if q["answer"] is None or (q["status"] == "waiting"
                                    and last_question[q["run_id"]] == q["id"]):
            details = {k: q["details"][k] for k in ("issues", "blocked_features")}
            visible.append({**{k: q[k] for k in ("id", "run_id", "project")},
                            "details": details, "answered": q["answer"] is not None,
                            "can_return": (q["answer"] is None and q["details"].get("triage_version", 0) < DECISION_TRIAGE_VERSION
                                           and q["status"] in {"waiting", "running"})})
    return jsonify(questions=visible), 200, {"Cache-Control": "no-store"}


@app.post("/decisions/suggest")
def suggest_decision():
    """Drafting never answers the question or starts a run."""
    body = request.get_json(silent=True)
    run_id = body.get("run_id") if isinstance(body, dict) else None
    try:
        run_key(run_id)
    except CheckpointError:
        return jsonify(ok=False, error="Choose a project in the Decision inbox."), 400
    qid = body.get("question_id")
    if not isinstance(qid, str) or not re.fullmatch(r"[0-9a-f]{64}", qid):
        return jsonify(ok=False, error="Choose an open question."), 400

    def open_question():
        return next((q for q in project_history.decisions(run_id)
                     if q["id"] == qid and q["answer"] is None and not q["reviewed_at"]
                     and q["status"] in {"running", "waiting", "started"}), None)

    if not adviser_lock.acquire(blocking=False):
        return jsonify(ok=False, error="The adviser is working on another draft. Try again shortly."), 409
    try:
        project = project_history.get(run_id)
        question = open_question() if project and project["workflow"] == "feature-crews" else None
        if question is None:
            return jsonify(ok=False, error="This question is no longer open."), 409
        advice = draft_decision(project["brief"], question["details"], ask=ask_role)
        if open_question() is None:
            return jsonify(ok=False, error="The question was closed while the adviser was drafting."), 409
    except (OSError, sqlite3.Error, ValueError, TypeError, SystemExit):
        return jsonify(ok=False, error="The adviser couldn’t draft a reply. You can still answer directly."), 503
    finally:
        adviser_lock.release()
    return jsonify(ok=True, advice=advice), 200, {"Cache-Control": "no-store"}


@app.post("/decisions/return-to-crews")
def return_to_crews():
    body = request.get_json(silent=True)
    run_id = body.get("run_id") if isinstance(body, dict) else None
    try:
        run_key(run_id)
    except CheckpointError:
        return jsonify(ok=False, error="Choose a saved project to re-review."), 400
    try:
        old = project_history.get(run_id)
        if not old or old["status"] not in {"waiting", "running"} or old["workflow"] != "feature-crews":
            return jsonify(ok=False, error="This project has no older Inbox questions to re-review."), 409
        if not run_checkpoint(run_id).verify():
            return jsonify(ok=False, error="This project has no reusable checkpoint."), 409
        started, error = start_run(old["brief"], autonomous=old["autonomous"], record=True,
                                   workflow="feature-crews", example=old["example"], resume_id=run_id,
                                   integration_checks=old["integration_checks"], review_legacy=True)
    except (OSError, sqlite3.Error, ValueError):
        return jsonify(ok=False, error="Could not re-review the Inbox. No answer was entered."), 503
    return jsonify(ok=started, error=error), (200 if started else 409)


@app.post("/decisions/answer")
@app.post("/decisions/continue")
def decision_reply():
    body = request.get_json(silent=True)
    run_id = body.get("run_id") if isinstance(body, dict) else None
    try:
        run_key(run_id)
    except CheckpointError:
        return jsonify(ok=False, error="Choose a project in the Decision inbox."), 400
    save = request.path.endswith("/answer")
    try:
        if save:
            qid, answer = body.get("question_id"), body.get("answer")
            if (not isinstance(qid, str) or not re.fullmatch(r"[0-9a-f]{64}", qid)
                    or not isinstance(answer, str) or not answer.strip() or len(answer) > 4000
                    or "\x00" in answer):
                return jsonify(ok=False, error="Enter a decision between 1 and 4,000 characters."), 400
            if not project_history.answer_decision(run_id, qid, answer.strip()):
                return jsonify(ok=False, error="This question was already answered or is no longer open."), 409
        started, error = continue_waiting(run_id)
    except (OSError, sqlite3.Error, ValueError):
        if not save:
            return jsonify(ok=False, error="Could not continue the saved run."), 503
        return jsonify(ok=False, error="Could not confirm continuation. Check the inbox before retrying."), 503
    if not save and not started:
        return jsonify(ok=False, error=error), 409
    return jsonify(ok=True, resumed=started)


@app.route("/state")
def state():
    io = run_state["io"]
    if io is None:
        return jsonify(log=[], stages=[], pending_prompt=None, pending_kind=None, pending_stage=None,
                       pending_id=None, done=True, run_id=None, stopping=False)
    with io.lock:
        return jsonify(log=list(io.log), stages=io.stage_snapshots(), pending_prompt=io.pending_prompt,
                        pending_kind=io.pending_kind, pending_stage=io.pending_stage,
                        pending_stage_id=io.pending_stage_id,
                        pending_id=io.pending_id, done=io.done, run_id=io.run_id, segment_id=io.segment_id,
                        stopping=io.stop_event.is_set(), outcome=io.outcome,
                        workflow=io.workflow, verification=io.verification,
                        goal_excerpt=io.goal.strip().splitlines()[0][:200] if io.goal.strip() else None,
                        autonomous=io.autonomous, keep_retrying=io.keep_retrying,
                        output_dir=io.output_dir, example_title=io.example,
                        elapsed_seconds=(time.time() - io.started_at
                                         if io.started_at and not io.done else None),
                        artifact_saved=io.artifact_saved,
                        verification_scope=(io.evidence or {}).get("scope"),
                        resumed=io.resumed,
                        workboard=[{**item, "lifecycle": list(item["lifecycle"])}
                                   for item in io.workboard.values()],
                        download_url=f"/runs/{io.run_id}/download"
                        if io.done and io.project_files and io.outcome != "stopped" else None)


DOWNLOAD_LABELS = {
    "PASS": ("verified", "Integration QA passed for this candidate."),
    "CHANGES_REQUIRED": ("draft", "Integration QA failed. This is an unverified draft."),
    "NOT_RUN": ("draft", "Integration QA did not run. This is an unverified draft."),
}
WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)


@app.get("/runs/<uuid:run_id>/patch")
def download_repo_patch(run_id):
    try:
        snapshot = project_history.repo_input(str(run_id))
        retained = candidate_store().load(str(run_id)) if snapshot else None
        if not retained:
            return "No repository patch is available for this run.", 404
        patch = draft_patch(snapshot, retained["files"])
        if not patch:
            return "No changes were proposed for the selected files.", 404
        filename = f"draft-{snapshot['commit'][:12]}.patch"
        response = send_file(BytesIO(patch.encode("utf-8")), as_attachment=True,
                             download_name=filename, mimetype="text/x-patch")
        response.headers["Cache-Control"] = "no-store"
        return response
    except (OSError, sqlite3.Error, ValueError):
        return "Could not verify the saved draft patch.", 503


@app.route("/runs/<run_id>/download")
def download_project(run_id):
    # Never read arbitrary filesystem paths: the store validates ID and integrity.
    io = run_state["io"]
    record = None
    if io is not None and io.run_id == run_id:
        with io.lock:
            if not io.done or io.outcome in {"stopped", "rejected"} or not io.project_files:
                return jsonify(error="That project is not available to download."), 404
            files = io.project_files
            evidence = io.evidence or {"verdict": "NOT_RUN", "checks": [],
                                      "reason": "No candidate-linked host evidence is available."}
    else:
        try:
            history_row = project_history.get(run_id)
            if history_row is None or history_row["status"] in {"started", "running", "stopped", "rejected"}:
                return jsonify(error="That project is not available to download."), 404
            record = candidate_store().load(run_id)
        except (OSError, ValueError, sqlite3.Error):
            return jsonify(error="Saved candidate failed its integrity check or is unavailable."), 422
        if record is None:
            return jsonify(error="That project is no longer available."), 404
        files = tuple((f["path"], f["content"]) for f in record["files"])
        evidence = record["evidence"]
    try:
        digest = candidate_digest([{"path": p, "content": c} for p, c in files])
    except ValueError:
        return jsonify(error="The candidate contains an unsafe archive path."), 422
    if evidence.get("verdict") == "PASS" and evidence.get("candidate_digest") != digest:
        return jsonify(error="Verification evidence does not match this candidate."), 422
    evidence = {**evidence, "candidate_digest": digest}
    verdict = evidence.get("verdict", "NOT_RUN")

    label, note = DOWNLOAD_LABELS.get(verdict, DOWNLOAD_LABELS["NOT_RUN"])
    archive = BytesIO()
    size = 0
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
        bundle.writestr("QA-STATUS.txt", f"{verdict or 'NOT_RUN'}\n{note}\n"
                         + evidence.get("scope", "") + "\n")
        bundle.writestr("verification.json", json.dumps(evidence, indent=2))
        bundle.writestr("candidate-sha256.txt", digest + "\n")
        for path, content in files:
            if not is_safe_relative_path(path):
                return jsonify(error="The candidate contains an unsafe archive path."), 422
            parts = PurePosixPath(path).parts
            if any(p.endswith((" ", ".")) or WINDOWS_DEVICE.match(p)
                   or any(ord(c) < 32 or c in '<>:"|?*' for c in p) for p in parts):
                return jsonify(error="The candidate contains a nonportable archive path."), 422
            try:
                data = content.encode("utf-8")
            except UnicodeEncodeError:
                return jsonify(error="The candidate contains invalid UTF-8 text."), 422
            size += len(data)
            if size > 10 * 1024 * 1024:
                return jsonify(error="The candidate exceeds the 10 MiB download limit."), 413
            bundle.writestr("project/" + "/".join(parts), data)
    archive.seek(0)
    response = send_file(archive, mimetype="application/zip", as_attachment=True,
                         download_name=f"project-{run_id[:8]}-{label}.zip")
    response.cache_control.no_store = True
    return response


@app.route("/stop", methods=["POST"])
def stop():
    io = run_state["io"]
    body = request.get_json(silent=True)
    run_id = body.get("run_id") if isinstance(body, dict) else None
    if isinstance(run_id, str) and (not io or io.done or io.run_id != run_id):
        try:
            with run_lock:
                if project_history.stop_waiting(run_id):
                    if io and run_state["io"] is io and io.run_id == run_id:
                        with io.lock:
                            io.outcome = "stopped"
                    return jsonify(ok=True)
        except (OSError, sqlite3.Error):
            return jsonify(ok=False, error="Could not record Stop."), 503
    persist = (lambda: project_history.update(io.run_id, "stopped")) if io and io.lease else None
    try:
        stopped = io is not None and io.request_stop(run_id, persist)
    except (OSError, sqlite3.Error, KeyError):
        return jsonify(ok=False, error="Could not record Stop. Try again."), 503
    return jsonify(ok=stopped), (200 if stopped else 409)


@app.route("/answer", methods=["POST"])
def answer():
    body = request.get_json()
    io = run_state["io"]
    if io is None or ("run_id" in body and body["run_id"] != io.run_id):
        return jsonify(ok=False), 409
    accepted = io.answer_prompt(body["prompt_id"], body["value"])
    return jsonify(ok=accepted), (200 if accepted else 409)


if __name__ == "__main__":
    app.run(debug=True, port=5050)
