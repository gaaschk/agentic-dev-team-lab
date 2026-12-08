"""Test-only launcher: the real web app process with deterministic loan replies and a
private temporary data folder. No model, router, secret or network service is used.

    python tests/loan_restart_server.py DATA_DIR PORT [--crash-at-peer-answer]

With --crash-at-peer-answer the submit crew's answer to the CLI crew's repair request
never returns, so the test can kill this process mid-repair.
"""
from pathlib import Path
import sys
import time

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

import webapp  # noqa: E402
from loan_crew_fixture import PEER_ANSWER, LoanModel  # noqa: E402
from team_agents.project_history import ProjectHistory  # noqa: E402
from team_agents.run_checkpoint import RunCheckpoint  # noqa: E402
from team_agents.qa_verify import runtime_problem  # noqa: E402

data, port = Path(sys.argv[1]), int(sys.argv[2])
mode = sys.argv[3] if len(sys.argv) > 3 else None
calls = data / ("calls-before-restart.log" if mode else "calls-after-restart.log")


def pause_at_boundary():
    (data / "crash-boundary").touch()
    while True:  # the test kills this process at the requested boundary
        time.sleep(60)


def hold(stage):
    with calls.open("a", encoding="utf-8") as log:
        log.write(stage + "\n")
    if mode == "--crash-at-peer-answer" and stage == PEER_ANSWER:
        pause_at_boundary()


if mode == "--crash-after-request":
    post_board = webapp.WebIO.post_board

    def post_and_pause(io, item):
        post_board(io, item)
        if item["id"] == "repair:cli:1" and item["status"] == "open":
            # The requester reply is in SQLite. The peer has not been dispatched.
            pause_at_boundary()

    webapp.WebIO.post_board = post_and_pause

if mode == "--crash-after-revision":
    reserve, complete = RunCheckpoint.reserve, RunCheckpoint.complete
    peer_replies = set()

    def reserve_peer(checkpoint, stage, input_digest):
        reservation = reserve(checkpoint, stage, input_digest)
        if stage == PEER_ANSWER:
            peer_replies.add(reservation)
        return reservation

    def save_and_pause(checkpoint, reservation, result):
        complete(checkpoint, reservation, result)
        if reservation in peer_replies:
            # The owner reply is in SQLite, before the workboard reports the revision.
            pause_at_boundary()

    RunCheckpoint.reserve, RunCheckpoint.complete = reserve_peer, save_and_pause


webapp.project_history = ProjectHistory(data / "project_history.sqlite3")
webapp.ask_role = LoanModel(hold=hold)
# Keep the real offline QA sandbox check; there is no router to reach.
webapp.operations_preflight = lambda verify=True: runtime_problem() if verify else None
webapp.app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)
