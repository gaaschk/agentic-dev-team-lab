"""Deterministic model replies for the fictional loan pilot. Nothing here calls a model.

The first build integrates badly on purpose: the CLI (loan.py) imports
submit_application, which the submit crew never published. Every bundled check
fails, so all four crews own a repair. Only the CLI crew can see what is missing,
but submit.py is not its file: it sends a concrete peer request, the submit crew
answers it with a revision, and the CLI crew rechecks it before host QA retests.
"""
import json
import threading

PATHS = {"draft": "draft.py", "submit": "submit.py", "status": "status.py", "cli": "loan.py"}
DEPENDS = {"draft": [], "submit": ["draft"], "status": ["draft"], "cli": ["draft", "submit", "status"]}

DRAFT = """import json
from pathlib import Path

STATE = Path("loan_state.json")


def load():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(records):
    STATE.write_text(json.dumps(records))


def create_draft():
    records = load()
    app_id = str(len(records) + 1)
    records[app_id] = "DRAFT"
    save(records)
    return app_id
"""

STATUS = """from draft import load


def lookup(app_id):
    records = load()
    if app_id not in records:
        return "NOT_FOUND " + app_id, 2
    return records[app_id] + " " + app_id, 0
"""

SUBMIT_FIRST = """from draft import load, save


def transition(app_id):
    records = load()
    records[app_id] = "SUBMITTED"
    save(records)
"""

SUBMIT_REVISED = """from draft import load, save


def submit_application(app_id):
    records = load()
    if app_id not in records:
        return "NOT_FOUND " + app_id, 2
    if records[app_id] == "SUBMITTED":
        return "ALREADY_SUBMITTED " + app_id, 0
    records[app_id] = "SUBMITTED"
    save(records)
    return "SUBMITTED " + app_id, 0
"""

CLI = """import sys

from draft import create_draft
from status import lookup
from submit import submit_application

command, *args = sys.argv[1:]
if command == "draft":
    print("DRAFT", create_draft())
else:
    line, code = (lookup if command == "status" else submit_application)(args[0])
    print(line)
    raise SystemExit(code)
"""

FIRST = {"draft": DRAFT, "submit": SUBMIT_FIRST, "status": STATUS, "cli": CLI}
NEED = ("Publish submit_application(app_id) in submit.py returning (line, exit_code): "
        "SUBMITTED <id> or ALREADY_SUBMITTED <id> with exit 0, NOT_FOUND <id> with exit 2.")
PEER_ANSWER = "submit: answer repair requests"
PEER_RECHECK = "cli: recheck repair requests"


def files(feature, content=None):
    return [{"path": PATHS[feature], "content": FIRST[feature] if content is None else content}]


def reply(stage, task):
    payload = json.loads(task.rsplit("\n", 1)[-1])
    if stage == "Product backlog":
        return {"epics": [{"title": "Fictional loan CLI", "features": [
            {"id": f, "title": f, "acceptance": [f"{f} meets the public CLI contract"], "depends_on": deps}
            for f, deps in DEPENDS.items()]}]}
    if stage == "Feature crew staffing":
        return {"crews": [{"feature": f, "lead": "architect", "critic": "qa", "builder": "implementer"}
                          for f in DEPENDS]}
    feature, _, phase = stage.partition(": ")
    if phase == "design":
        return {"interface": f"{PATHS[feature]} for {feature}", "plan": f"Build {feature}"}
    if phase == "cross-crew challenge":
        return {"findings": []}
    if phase == "reply and revise":
        return {"interface": f"{PATHS[feature]} for {feature}", "plan": f"Build {feature}",
                "answers": [], "blockers": [], "requests": []}
    if phase == "build preview":
        return {"files": files(feature)}
    if phase == "integration repair":
        assert payload["failures"] and all("duration_seconds" not in run for check in payload["failures"]
                                           for run in check.get("invocations", []))
        return {"files": files(feature),
                "requests": [{"target": "submit", "concern": NEED}] if feature == "cli" else []}
    if stage == PEER_ANSWER:
        return {"files": files("submit", SUBMIT_REVISED),
                "answers": [{"finding_id": item["finding_id"], "answer": "Published submit_application."}
                            for item in payload["requests"]]}
    if stage == PEER_RECHECK:
        published = "def submit_application" in payload["owner_files"]["submit"][0]["content"]
        return {"verified": [item["finding_id"] for item in payload["your_requests"]] if published else [],
                "requests": [] if published else [{"target": "submit", "concern": NEED}]}
    raise AssertionError(f"Unexpected stage: {stage}")


class LoanModel:
    """A stand-in for ask_role. hold(stage) may block or raise to simulate a crash."""

    def __init__(self, hold=None):
        self.calls = []
        self.hold = hold
        self.lock = threading.Lock()

    def __call__(self, system, task, *, stage, **kwargs):
        with self.lock:
            self.calls.append(stage)
        if self.hold:
            self.hold(stage)
        return json.dumps(reply(stage, task))
