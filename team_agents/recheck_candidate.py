"""Recheck an archived failed Feature Crews candidate without running any agents."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from uuid import UUID

from examples import load_integration_checks
from team_agents.candidate_store import CandidateStore
from team_agents.project_history import DEFAULT_PATH
from team_agents.run_checkpoint import run_key
from workflows.integration_qa import select_suite


def recheck(history_path, run_id):
    run_id = str(UUID(hex=run_key(run_id)))
    path = Path(history_path).absolute()
    if path.is_symlink():
        raise ValueError("Project history must not be a symlink.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        run = db.execute(
            "SELECT example, integration_checks FROM runs WHERE id = ? "
            "AND workflow = 'feature-crews' AND status = 'failed'",
            (run_id,),
        ).fetchone()
    if run is None:
        raise ValueError("Only an archived failed Feature Crews run can be rechecked.")

    archived = CandidateStore(path.parent / "candidates").load(run_id)
    if archived is None:
        raise ValueError("The failed run did not retain a final candidate.")
    prior = archived["evidence"]
    candidate = archived["candidate_digest"]
    if prior.get("verdict") not in {"CHANGES_REQUIRED", "NOT_RUN"} or prior.get("candidate_digest") != candidate:
        raise ValueError("The archive lacks matching failed or unrun verification evidence.")

    example, checks_json = run
    checks = load_integration_checks(example) if example else json.loads(checks_json or "null")
    suite = select_suite(example, checks)
    if suite is None or suite.digest != prior.get("suite_digest"):
        raise ValueError("The original integration suite is missing or has changed; no check was run.")

    current = suite.run(archived["files"])
    if current.get("candidate_digest") != candidate or current.get("suite_digest") != suite.digest:
        raise ValueError("New verification did not match the archived candidate and suite.")
    verdict = current.get("verdict")
    if verdict not in {"PASS", "CHANGES_REQUIRED", "NOT_RUN"}:
        raise ValueError("The integration suite returned an unknown verdict.")
    return {"run_id": run_id, "candidate_digest": candidate, "suite_digest": suite.digest,
            "archived_verdict": prior["verdict"], "recheck_verdict": verdict,
            "checks": [{key: item[key] for key in ("name", "status") if key in item}
                       for item in current.get("checks", [])],
            "archive_changed": False, "published": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--history", type=Path, default=DEFAULT_PATH)
    args = parser.parse_args()
    try:
        report = recheck(args.history, args.run_id)
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        parser.exit(2, f"Candidate recheck unavailable: {exc}\n")
    print(json.dumps(report, indent=2))
    return {"PASS": 0, "CHANGES_REQUIRED": 1, "NOT_RUN": 2}[report["recheck_verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
