"""Rehearse two verified fictional browser releases without changing deployment."""
import argparse
import json
from pathlib import Path

from .candidate_store import CandidateStore
from .project_history import DEFAULT_PATH, ProjectHistory
from .run_checkpoint import run_key
from workflows.browser_qa import LoanBrowserSuite


def verified(history, store, run_id):
    run_key(run_id)
    run = history.get(run_id)
    if not run or run["example"] != "loan-browser-pilot" or run["status"] != "completed":
        raise ValueError("Choose a completed fictional browser sample run.")
    candidate = store.load(run_id)
    if not candidate or candidate["evidence"].get("verdict") != "PASS":
        raise ValueError("Both fictional releases must have verified browser evidence.")
    return candidate["files"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("replacement")
    parser.add_argument("--history", type=Path, default=DEFAULT_PATH)
    args = parser.parse_args()
    try:
        history = ProjectHistory(args.history)
        store = CandidateStore(args.history.parent / "candidates")
        files = [verified(history, store, run_id) for run_id in (args.base, args.replacement)]
        result = LoanBrowserSuite().rehearse_rollback(*files)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Rollback rehearsal could not run: {exc}\n")
    print(json.dumps(result, indent=2))
    if not result["rollback_verified"]:
        parser.exit(1)


if __name__ == "__main__":
    main()

