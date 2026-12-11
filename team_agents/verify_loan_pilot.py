"""Opt-in real-model browser proof. Never connects to a running Dev Team server."""
import argparse
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time

from .run_checkpoint import RunCheckpoint, run_key

TARGET = "intake: build preview"
RESTART = 77
MAX_CALLS = 90


def options(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Use the configured router and make real model calls")
    parser.add_argument("--max-calls", type=int, default=MAX_CALLS, help="Combined budget across both processes (1–90)")
    args = parser.parse_args(argv)
    if not args.execute:
        parser.error("Pass --execute to approve real model calls for the proof.")
    if not 1 <= args.max_calls <= MAX_CALLS:
        parser.error("Choose a combined call budget between 1 and 90.")
    return args


def restart_marker(workspace, run_id):
    """Capture completed calls and the reservation boundary in one snapshot."""
    database = workspace / "run_checkpoints.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT id, stage, state FROM crew_calls WHERE run_id=? ORDER BY id",
                          (run_key(run_id),)).fetchall()
    completed = [row_id for row_id, _, state in rows if state == "done"]
    if not any(stage == TARGET and state == "done" for _, stage, state in rows):
        raise ValueError("Cannot interrupt before the Intake reply is saved.")
    return {"run_id": run_id, "saved": len(completed), "completed_ids": completed,
            "last_call_id": rows[-1][0]}


def verdict(workspace, interruption, state, candidate):
    run_id = state["run_id"]
    key = run_key(run_id)
    database = workspace / "run_checkpoints.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT id, stage, input_digest, state FROM crew_calls WHERE run_id=?",
                          (key,)).fetchall()
    saved_ids = set(interruption.get("completed_ids", ()))
    boundary = interruption.get("last_call_id", 0)
    saved = {(stage, input_digest) for row_id, stage, input_digest, status in rows
             if row_id in saved_ids and row_id <= boundary and status == "done"}
    replayed = sorted({stage for row_id, stage, input_digest, _ in rows
                       if row_id > boundary and (stage, input_digest) in saved})
    reused = (run_id == interruption["run_id"] and len(saved) == interruption["saved"]
              and any(stage == TARGET for stage, _ in saved) and not replayed
              and any(msg == f"[checkpoint] Reused completed reply: {TARGET}" for msg in state["log"]))
    evidence = candidate["evidence"] if candidate else {}
    passed = bool(reused and state["verification"] == "PASS" and state["outcome"] == "completed"
                  and evidence.get("verdict") == "PASS")
    return {"passed": passed, "run_id": run_id, "resumed_without_replaying_intake": reused,
            "source_commit": (workspace / "source.commit").read_text(encoding="ascii").strip(),
            "saved_before_restart": interruption["saved"], "replayed_completed_stages": replayed,
            "intake_attempts": sum(stage == TARGET for _, stage, _, _ in rows),
            "model_calls": len(rows), "browser_verdict": state["verification"], "run_outcome": state["outcome"],
            "failed_stages": [stage["name"] for stage in state.get("stages", [])
                              if stage["status"] == "failed"][:16],
            "candidate_digest": evidence.get("candidate_digest"), "checks": evidence.get("checks", []),
            "repair_blocker": evidence.get("repair_blocker")}



def early_verdict(workspace, state):
    """Record failure before the restart barrier without persisting model text."""
    run_id = state["run_id"]
    key = run_key(run_id)
    database = workspace / "run_checkpoints.sqlite3"
    attempts = []
    total = 0
    if database.is_file():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            total, = db.execute("SELECT count(*) FROM crew_calls WHERE run_id=?", (key,)).fetchone()
            attempts = db.execute("SELECT stage, state FROM crew_calls WHERE run_id=? "
                                  "AND state != 'done' ORDER BY id DESC LIMIT 8", (key,)).fetchall()
    return {"passed": False, "run_id": run_id, "resumed_without_replaying_intake": False,
            "source_commit": (workspace / "source.commit").read_text(encoding="ascii").strip(),
            "restart_reached": False, "model_calls": total, "browser_verdict": state["verification"],
            "run_outcome": state["outcome"],
            "failed_stages": [stage["name"] for stage in state.get("stages", [])
                              if stage["status"] == "failed"][:16],
            "unfinished_attempts": [{"stage": stage, "status": status} for stage, status in attempts]}


def child(workspace, mode, max_calls):
    # Scope only this subprocess. No live browser server or production data is opened.
    for key in list(os.environ):
        if key.startswith(("LAB_SLACK_", "LAB_GITHUB_")):
            os.environ.pop(key)
    import webapp
    from .project_history import ProjectHistory

    webapp.project_history = ProjectHistory(workspace / "proof-history.sqlite3")
    webapp.run_checkpoint = lambda run_id: RunCheckpoint(
        workspace / "run_checkpoints.sqlite3", run_id, limit=max_calls)

    with webapp.app.test_client() as client:
        marker = workspace / "interruption.json"
        if mode == "fresh":
            actual = webapp.run_feature_crews

            def interrupt_after_checkpoint(*args, **kwargs):
                report = kwargs["progress"]

                def progress(name, status, result):
                    if (name, status) == (TARGET, "done"):
                        io = webapp.run_state["io"]
                        webapp.run_checkpoint(io.run_id).verify()
                        summary = restart_marker(workspace, io.run_id)
                        # The model reply was already committed. Stop only this proof process.
                        marker.write_text(json.dumps(summary), encoding="utf-8")
                        os._exit(RESTART)
                    report(name, status, result)

                kwargs["progress"] = progress
                return actual(*args, **kwargs)

            webapp.run_feature_crews = interrupt_after_checkpoint
            response = client.post("/start", json={"example": "loan-browser-pilot",
                                                     "workflow": "feature-crews", "autonomous": True})
        else:
            interruption = json.loads(marker.read_text(encoding="utf-8"))
            response = client.post("/resume", json={"run_id": interruption["run_id"]})
        if response.status_code != 200:
            print("The isolated web app refused to start or resume the proof.", file=sys.stderr)
            return 1
        while True:
            state = client.get("/state").get_json()
            if state["done"]:
                if mode == "fresh":
                    record = early_verdict(workspace, state)
                    (workspace / "proof.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
                    print("The run finished before the planned restart.", file=sys.stderr)
                    return 1
                record = verdict(workspace, interruption, state, webapp.candidate_store().load(state["run_id"]))
                (workspace / "proof.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
                return 0 if record["passed"] else 1
            time.sleep(.5)


def worker_environment(parent, marker):
    permitted = {"HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "DEFAULT_MODEL",
                 "SMART_ROUTER_URL", "SMART_ROUTER_API_KEY", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
                 "LAB_CREW_WORKERS"}
    env = {k: v for k, v in parent.items() if k in permitted or (
        k.startswith("LAB_") and k.endswith("_MODEL") and not k.startswith(("LAB_SLACK_", "LAB_GITHUB_")))}
    return {**env, "LAB_PRIVATE_PROOF_WORKER": marker, "PYTHONDONTWRITEBYTECODE": "1"}


def stage_source(workspace):
    """Archive committed code so a live checkout update cannot change a proof in flight."""
    root = Path(__file__).resolve().parents[1]
    revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                                       timeout=10).decode().strip()
    data = subprocess.check_output(["git", "-C", str(root), "archive", "--format=tar", revision], timeout=30)
    source = workspace / "source"
    source.mkdir()
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(source, filter="data")
    (workspace / "source.commit").write_text(revision + "\n", encoding="ascii")
    return source


def main():
    # Workers only accept a new parent-created directory, never a project/DB path.
    marker = os.environ.pop("LAB_PRIVATE_PROOF_WORKER", None)
    if marker:
        path, mode, limit = sys.argv[1:]
        workspace = Path(path).resolve()
        if mode not in {"fresh", "resume"} or not 1 <= int(limit) <= MAX_CALLS:
            return 2
        if not workspace.name.startswith("lab-browser-proof-") or (workspace / ".proof").read_text() != marker:
            return 2
        os.umask(0o077)
        return child(workspace, mode, int(limit))
    args = options()
    if not os.environ.get("SMART_ROUTER_URL") or not os.environ.get("SMART_ROUTER_API_KEY"):
        print("Configure the same router URL and credential used by the local Dev Team.", file=sys.stderr)
        return 2
    workspace = Path(tempfile.mkdtemp(prefix="lab-browser-proof-")).resolve()
    marker = os.urandom(24).hex()
    (workspace / ".proof").write_text(marker, encoding="ascii")
    env = worker_environment(os.environ, marker)
    try:
        source = stage_source(workspace)
    except (OSError, tarfile.TarError, subprocess.SubprocessError):
        print("The proof needs a local Git checkout with a committed revision.", file=sys.stderr)
        return 2
    if not (source / "team_agents/verify_loan_pilot.py").is_file():
        print("The proof runner is not in the committed revision.", file=sys.stderr)
        return 2

    def work(mode):
        with (workspace / "proof.log").open("ab") as log:
            return subprocess.run([sys.executable, "-B", "-m", "team_agents.verify_loan_pilot",
                                   str(workspace), mode, str(args.max_calls)], env=env, cwd=source,
                                  stdout=log, stderr=subprocess.STDOUT, check=False).returncode

    print(f"Isolated proof directory: {workspace}", flush=True)
    if work("fresh") != RESTART or not (workspace / "interruption.json").is_file():
        print("The proof did not reach its committed Intake restart point.", file=sys.stderr)
        if (workspace / "proof.json").is_file():
            print((workspace / "proof.json").read_text(encoding="utf-8"))
        return 1
    status = work("resume")
    if (workspace / "proof.json").is_file():
        print((workspace / "proof.json").read_text(encoding="utf-8"))
    return status


if __name__ == "__main__":
    sys.exit(main())
