"""Synthetic loan CLI: a shared contract with independently scored outcomes."""
import json
from pathlib import Path

BRIEF = """Build a fictional loan application CLI. No real applicants, lenders,
credit decisions, interest calculations, funding, or network calls.

Use four feature IDs: draft (durable storage and draft creation), submit
(state transition), status (read-only lookup), and cli (command dispatch and
printing). Submit and status depend on draft's storage contract, not on each
other. CLI depends on the other three. Give each feature separate Python
files and agree on their interfaces before building. The CLI owns loan.py
and delegates to the other features instead of absorbing their logic.

Each command starts a new process in the same working directory. Use a
local data file there and standard-library Python only. Sample names and
amounts are synthetic. Application IDs are decimal integers, starting at 1
and increasing by 1 for each new draft.

Public CLI contract (stdout is one line; no prompts):
- python3 loan.py draft Casey 35000 prints DRAFT 1; a second draft prints DRAFT 2.
- python3 loan.py status 1 prints DRAFT 1 or SUBMITTED 1 according to stored state.
- python3 loan.py submit 1 records one durable transition and prints SUBMITTED 1.
- Repeating submit on the same ID prints ALREADY_SUBMITTED 1 without changing state.
- An unknown ID prints NOT_FOUND <id> for status or submit, exits 2, and does
  not create a record. All outcomes above except NOT_FOUND exit 0.
- Submitting one application does not change any other application's state.

Do not implement concurrent process writes, external services, or repayment."""
CHECKS = json.loads(Path(__file__).with_name("checks.json").read_text(encoding="utf-8"))
