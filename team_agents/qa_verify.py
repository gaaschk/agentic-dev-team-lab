"""QA Verify: run the approved QA plan against the exact candidate.

The QA Plan agent maps each planned check, by its index, to declarative Python
CLI invocations. The host runs them without a shell, in a fresh copy of the
candidate inside an offline macOS sandbox, and only the processes' real
results decide the verdict. A model never writes a command line."""

import ast
import json
import os
import subprocess
import tempfile
import time
from copy import deepcopy
from pathlib import Path

from . import sandbox
from .agent_retry import RetryableAgentError
from .candidate_store import candidate_digest
from .implementer_agent import is_safe_relative_path
from .model_config import agent_model

TIMEOUT = 10  # seconds per process
MAX_INVOCATIONS = 5  # per check, run in order in one copy
MAX_ARGS, MAX_TEXT, MAX_STDIN, MAX_ASSERTIONS = 20, 2000, 10000, 5
OUTPUT_CAP = 256 * 1024  # bytes any file the process writes may reach, stdout included
SHOWN = 2000  # characters of each stream kept in the result
MATCHES = ("equals", "contains", "not_contains")
# Host-authored launcher: caps file sizes, then runs the entrypoint as `python3 file.py` would.
LAUNCH = ("import os, resource, runpy, sys\n"
          f"resource.setrlimit(resource.RLIMIT_FSIZE, ({OUTPUT_CAP}, {OUTPUT_CAP}))\n"
          "sys.argv = sys.argv[1:]\n"
          "sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[0])))\n"
          "runpy.run_path(sys.argv[0], run_name='__main__')\n")
ENVIRONMENT = (f"Host-run: python3 on a fresh copy of the candidate per check, in the macOS sandbox "
               f"with no network and no shell, {TIMEOUT}s per process.")
# What QA Plan classifies each check against, before any code exists.
RUNTIME = ("`python3 <entrypoint.py> <args...>` with optional stdin, run by the host on a fresh copy "
           "of the candidate in an offline macOS sandbox with only the Python standard library: no "
           "shell, network, installed packages, browser, database server, other service, or person.")
SUMMARY = {
    "PASS": "Every planned check ran against this exact candidate and passed.",
    "CHANGES_REQUIRED": "A planned check failed when run against this candidate.",
    "NOT_RUN": "At least one planned check could not run here. That is not a pass; nothing is published.",
}

_TEXT = {"type": "string"}


def _object(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


INVOCATION = ("entrypoint", "args", "stdin", "expected_exit", "stdout")
VERIFY_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "qa_verify_mapping",
        "strict": True,
        "schema": _object({"checks": {"type": "array", "items": _object({
            "check_index": {"type": "integer"},
            "supported": {"type": "boolean"},
            "reason": _TEXT,
            "invocations": {"type": "array", "items": _object({
                "entrypoint": _TEXT,
                "args": {"type": "array", "items": _TEXT},
                "stdin": _TEXT,
                "expected_exit": {"type": "integer"},
                "stdout": {"type": "array", "items": _object({
                    "match": {"type": "string", "enum": list(MATCHES)}, "text": _TEXT})},
            })},
        })}}),
    },
}

TASK = (
    "Map every planned QA check below, by its check_index, to Python command-line runs of the "
    "candidate, or mark it unsupported with a reason. The host runs each invocation as "
    "`python3 <entrypoint> <args...>` with optional stdin, in an offline sandbox with only the "
    "Python standard library: no shell, network, installed packages, browser, database server, or "
    "other service. Invocations in one check run in order in the same fresh copy of the candidate, "
    "so state one saves is seen by the next; checks never share state. Give each invocation its "
    "expected exit code and at least one stdout assertion (equals, contains, not_contains) that "
    "together show the check's expected result. Translate the approved check; do not change, drop, "
    "weaken, or add requirements. Use only entrypoints from candidate_files. If a check cannot be "
    "shown this way, set supported to false, leave invocations empty, and say why: an unsupported "
    "check blocks publication and never counts as passing. Return only JSON."
)


def _bad(index, why):
    raise RetryableAgentError(f"QA Verify check {index}: {why}.")


def _text(value, limit, empty=False):
    return (isinstance(value, str) and len(value) <= limit and "\0" not in value
            and (empty or bool(value.strip())))


def _invocation(index, run, files):
    if not isinstance(run, dict) or set(run) != set(INVOCATION):
        _bad(index, "each invocation needs exactly " + ", ".join(INVOCATION))
    entry = run["entrypoint"]
    if not (isinstance(entry, str) and is_safe_relative_path(entry) and entry.endswith(".py")
            and entry in files):
        _bad(index, "entrypoint must be a .py file from candidate_files")
    if (not isinstance(run["args"], list) or len(run["args"]) > MAX_ARGS
            or not all(_text(arg, MAX_TEXT, empty=True) for arg in run["args"])):
        _bad(index, f"args must be at most {MAX_ARGS} strings")
    if not _text(run["stdin"], MAX_STDIN, empty=True):
        _bad(index, f"stdin must be a string of at most {MAX_STDIN} characters")
    if type(run["expected_exit"]) is not int or not 0 <= run["expected_exit"] <= 255:
        _bad(index, "expected_exit must be 0 to 255")
    stdout = run["stdout"]
    if (not isinstance(stdout, list) or not 1 <= len(stdout) <= MAX_ASSERTIONS
            or any(not isinstance(a, dict) or set(a) != {"match", "text"} or a["match"] not in MATCHES
                   or not _text(a["text"], MAX_TEXT) for a in stdout)):
        _bad(index, f"each invocation needs 1 to {MAX_ASSERTIONS} stdout assertions")


def parse_mapping(raw, count, files):
    """Exactly one entry per planned check, sorted by check_index."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise RetryableAgentError("QA Verify did not return clean JSON.") from None
    if not isinstance(data, dict) or set(data) != {"checks"} or not isinstance(data["checks"], list):
        raise RetryableAgentError("QA Verify returned an invalid mapping.")
    fields = {"check_index", "supported", "reason", "invocations"}
    for check in data["checks"]:
        if (not isinstance(check, dict) or set(check) != fields or type(check["check_index"]) is not int
                or type(check["supported"]) is not bool or not isinstance(check["invocations"], list)):
            raise RetryableAgentError("QA Verify returned a check with invalid fields.")
    indexes = sorted(check["check_index"] for check in data["checks"])
    if indexes != list(range(1, count + 1)):
        raise RetryableAgentError(f"QA Verify must map each planned check 1 to {count} exactly once.")
    for check in data["checks"]:
        index, runs = check["check_index"], check["invocations"]
        if not check["supported"]:
            if runs or not _text(check["reason"], MAX_TEXT):
                _bad(index, "an unsupported check needs a reason and no invocations")
            continue
        if not 1 <= len(runs) <= MAX_INVOCATIONS:
            _bad(index, f"a supported check needs 1 to {MAX_INVOCATIONS} invocations")
        for run in runs:
            _invocation(index, run, files)
    return sorted(data["checks"], key=lambda check: check["check_index"])


def request_mapping(failure, plan, design, qa_plan, proposal, *, decide, profile):
    """The verifier sees the approved criteria and interface, the planned checks,
    and the candidate's file names, never its contents."""
    files = [file["path"] for file in proposal["files"]]
    checks = [{"check_index": index, **check} for index, check in enumerate(qa_plan["checks"], start=1)]
    task = TASK
    if failure is not None:
        task += " Correct the prior failure: " + str(failure).split(" (request ID:", 1)[0]
    task += "\n\n" + json.dumps({
        "criteria": [{"criterion_id": number, "requirement": text}
                     for number, text in enumerate(plan["acceptance_criteria"], start=1)],
        "public_interface": design["interface"],
        "planned_checks": checks,
        "candidate_files": files,
    })
    # Its own stage name, not the agent's: no workbench preparation, so the
    # verifier never runs anything itself.
    raw = decide(profile.instructions(), task, response_format=VERIFY_FORMAT,
                 model=agent_model(profile, "LAB_QA_MODEL"), stage=f"{profile.role} — QA Verify")
    return parse_mapping(raw, len(checks), set(files))


def source_problems(proposal):
    """Why this candidate gives QA Verify nothing to run, or []. It needs at least
    one non-empty Python file, and every Python file must parse. Parsing never runs it."""
    problems, runnable = [], False
    for file in proposal["files"]:
        if not file["path"].endswith(".py"):
            continue
        try:
            runnable |= bool(ast.parse(file["content"], file["path"]).body)
        except SyntaxError as exc:
            problems.append(f"{file['path']} does not parse as Python ({exc.msg}, line {exc.lineno})")
        except (ValueError, RecursionError, MemoryError) as exc:
            problems.append(f"{file['path']} does not parse as Python ({type(exc).__name__})")
    if not runnable and not problems:
        paths = ", ".join(file["path"] for file in proposal["files"][:20])
        problems.append("it has no non-empty Python source file for `python3 <file>.py` to run, only: "
                        f"{paths}. Return the complete implementation of the approved plan and "
                        "design, not only configuration")
    return problems


def unavailable():
    """Why nothing can run here, or None. There is no fallback to the host shell."""
    if os.getenv("LAB_AGENT_SHELL") == "0":
        return "Shell commands are disabled (LAB_AGENT_SHELL=0)."
    if not sandbox.available():
        return "The macOS sandbox is not available here."
    return None


def runtime_problem(check_stop=lambda: None):
    """Why python3 cannot start in the offline sandbox here, or None. Its scratch
    folder is never a candidate copy."""
    blocked = unavailable()
    if blocked:
        return blocked
    with tempfile.TemporaryDirectory(prefix="lab-qa-runtime-") as tmp:
        (Path(tmp) / "runtime").mkdir()
        try:
            check_stop()
            code, _, err = _process(["python3", "-I", "-S", "-c", "pass"], Path(tmp) / "runtime")
        except OSError as exc:
            code, err = 1, str(exc)
    if code != 0:
        return "Python 3 could not start in the sandbox: " + (err.strip()[:200] or f"exit {code}")
    return None


def _process(argv, scratch, stdin=""):
    """(exit code, or None on a timeout; stdout; stderr) of one sandboxed process."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            code = sandbox.run_offline(argv, scratch, stdin=stdin.encode(), stdout=out, stderr=err,
                                       timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            code = None
        out.seek(0)
        err.seek(0)
        return (code, out.read(OUTPUT_CAP).decode(errors="replace"),
                err.read(OUTPUT_CAP).decode(errors="replace"))


def _materialize(proposal, root):
    root.mkdir()
    for file in proposal["files"]:
        if not is_safe_relative_path(file["path"]):
            raise OSError(f"unsafe path {file['path']!r}")
        target = root / file["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file["content"], encoding="utf-8")


def _assertion(stdout, expected):
    match, text = expected["match"], expected["text"]
    ok = {"equals": stdout.strip() == text.strip(), "contains": text in stdout,
          "not_contains": text not in stdout}[match]
    return None if ok else f"stdout does not satisfy {match} {text!r}"


def _run_check(mapping, proposal, root, check_stop):
    """Each invocation in order in one fresh copy; the first problem ends the check."""
    scratch = root / f"check-{mapping['check_index']}"
    _materialize(proposal, scratch)
    runs = []
    for run in mapping["invocations"]:
        check_stop()
        argv = ["python3", "-I", "-B", "-S", "-c", LAUNCH, run["entrypoint"], *run["args"]]
        started = time.monotonic()
        code, out, err = _process(argv, scratch, run["stdin"])
        duration_seconds = time.monotonic() - started
        if code is None:
            problems = [f"timed out after {TIMEOUT}s"]
        else:
            problems = [] if code == run["expected_exit"] else [
                f"exit {code}, expected {run['expected_exit']}"]
            problems += [p for p in (_assertion(out, a) for a in run["stdout"]) if p]
        if len(out.encode(errors="replace")) >= OUTPUT_CAP or len(err.encode(errors="replace")) >= OUTPUT_CAP:
            problems.append("process reached the output limit")
        runs.append({"command": ["python3", run["entrypoint"], *run["args"]],
                     **({"stdin": run["stdin"][:SHOWN]} if run["stdin"] else {}),
                     "exit": code, "stdout": out[:SHOWN], "stderr": err[:SHOWN], "problems": problems,
                     "duration_seconds": duration_seconds})
        if problems:
            return "FAIL", runs
    return "PASS", runs


def verify(failure, plan, design, qa_plan, proposal, *, decide, profile, check_stop=lambda: None):
    """PASS only if every planned check ran and passed. A failed check is
    CHANGES_REQUIRED, for the Implementer; anything that could not run is
    NOT_RUN, which no revision can fix, so it stops the run."""
    # Freeze the source before asking a model or launching a process: the digest
    # describes exactly the copies exercised, even if a caller later edits input.
    proposal = deepcopy(proposal)
    digest = candidate_digest(proposal["files"])
    mappings = request_mapping(failure, plan, design, qa_plan, proposal, decide=decide, profile=profile)
    blocked = runtime_problem(check_stop) if any(m["supported"] for m in mappings) else None
    results = []
    with tempfile.TemporaryDirectory(prefix="lab-qa-verify-") as tmp:
        root = Path(tmp)
        for mapping, check in zip(mappings, qa_plan["checks"]):
            check_stop()
            row = {"check_index": mapping["check_index"], "criterion_id": check["criterion_id"],
                   "name": check["name"]}
            if not mapping["supported"]:
                row.update(status="NOT_RUN", reason="Unsupported here: " + mapping["reason"])
            elif blocked:
                row.update(status="NOT_RUN", reason=blocked)
            else:
                try:
                    status, runs = _run_check(mapping, proposal, root, check_stop)
                    row.update(status=status, invocations=runs)
                except OSError as exc:
                    row.update(status="NOT_RUN", reason=f"Could not run the check: {exc}")
            results.append(row)
    statuses = {row["status"] for row in results}
    verdict = "NOT_RUN" if "NOT_RUN" in statuses else "CHANGES_REQUIRED" if "FAIL" in statuses else "PASS"
    return {"verdict": verdict, "summary": SUMMARY[verdict], "environment": ENVIRONMENT,
            "candidate_digest": digest, "checks": results}
