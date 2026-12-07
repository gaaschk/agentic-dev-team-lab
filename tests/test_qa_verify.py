"""QA Verify: the approved QA plan, run against the exact candidate by the host.

The managed-run tests script every model answer and replace the sandboxed
process with a fake that reads the materialized candidate, so they run on any
platform. RealSandboxTests run real processes where the macOS sandbox works."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from team_agents import sandbox
from team_agents.agent_retry import AgentRetry, RetryableAgentError
from team_agents.candidate_store import candidate_digest
from team_agents.profiles import load_profiles
from team_agents.qa_verify import LAUNCH, parse_mapping, runtime_problem, source_problems, verify
from team_agents.reviewer_agent import ask_agent_reviewer
from tests.test_managed import PASS, team
from tests.test_plan_release import DESIGN, PLAN
from tests.test_qa_agent import NOT_MAPPED, QA_PLAN, RUNNABLE_QA_PLAN
from workflows.managed import assemble
from workflows.revisions import run_delivery

GOOD = {"files": [{"path": "notes.py", "content": "print('saved: milk')"}]}
BROKEN = {"files": [{"path": "notes.py", "content": "raise SystemExit('BROKEN')"}]}


def invocation(args, text, match="contains", exit_code=0):
    return {"entrypoint": "notes.py", "args": args, "stdin": "", "expected_exit": exit_code,
            "stdout": [{"match": match, "text": text}]}


MAPPED = {"checks": [{"check_index": 1, "supported": True, "reason": "",
                      "invocations": [invocation(["add", "milk"], "saved: milk")]}]}


def fake_process(argv, own, *, stdin, stdout, stderr, timeout):
    """Stands in for the sandbox: answers from the candidate file it was given."""
    if argv == ["python3", "-I", "-S", "-c", "pass"]:
        return 0
    assert argv[:6] == ["python3", "-I", "-B", "-S", "-c", LAUNCH], argv  # never a shell
    content = (Path(own) / argv[6]).read_text()
    if "BROKEN" in content:
        stderr.write(b"BROKEN\n")
        return 1
    stdout.write(b"saved: milk\n")
    return 0


class Scripted:
    """Scripted answers by output format; the Implementer answers from a queue."""

    def __init__(self, *proposals, mapping=MAPPED, qa_plan=RUNNABLE_QA_PLAN):
        self.proposals, self.mapping, self.qa_plan, self.calls = list(proposals), mapping, qa_plan, []

    def decide(self, role, task, *, stage, response_format=None, **_):
        self.calls.append((stage, task))
        name = response_format["json_schema"]["name"]
        if name == "implementation_files":
            return json.dumps(self.proposals.pop(0))
        if name == "qa_verify_mapping":
            return json.dumps(self.mapping)
        raise AssertionError(name)

    def artifacts(self, *, stage, output_format, **_):
        self.calls.append((stage, ""))
        return {"release_plan": json.dumps(PLAN), "technical_design": json.dumps(DESIGN),
                "qa_runtime_test_plan": json.dumps(self.qa_plan),
                "review_verdict": PASS}[output_format["json_schema"]["name"]]

    def nodes(self, plan=None):
        return assemble(plan or team(), decide=self.decide, artifact_runner=self.artifacts,
                        review=partial(ask_agent_reviewer, decide=self.decide,
                                       artifact_runner=self.artifacts))

    def stages(self):
        return [stage for stage, _ in self.calls]

    def tasks(self, stage):
        return [task for name, task in self.calls if name == stage]


def sandboxed(available=True, shell="1", process=fake_process):
    stack = contextlib.ExitStack()
    stack.enter_context(patch.dict(os.environ, {"LAB_AGENT_SHELL": shell}))
    stack.enter_context(patch.object(sandbox, "available", lambda: available))
    stack.enter_context(patch.object(sandbox, "run_offline", process))
    return stack


def deliver(scripted, *, revise=True, retry="s"):
    """The web UI's delivery loop. Returns (final state or None, stop message, revisions)."""
    revised, outputs = [], {}
    controls = dict(retry=AgentRetry(prompt=lambda text: retry), prompt=lambda text: "y",
                    emit=lambda text: None,
                    on_output=lambda name, result, rendered, ok: outputs.update({name: result}))
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            state = run_delivery(scripted.nodes(), {"goal": "g"}, **controls,
                                 revise=(lambda node: revised.append(node.name)) if revise else None)
            return state, None, revised, outputs
        except SystemExit as exc:
            return None, str(exc), revised, outputs


class MappingTests(TestCase):
    def test_every_planned_check_is_mapped_once_to_a_candidate_entrypoint(self):
        files = {"notes.py"}
        self.assertEqual(parse_mapping(json.dumps(MAPPED), 1, files), MAPPED["checks"])
        self.assertEqual(parse_mapping(json.dumps(NOT_MAPPED), 1, files), NOT_MAPPED["checks"])
        run = MAPPED["checks"][0]["invocations"][0]
        for bad, reason in (
                ({"checks": []}, "exactly once"),
                ({"checks": MAPPED["checks"] * 2}, "exactly once"),
                ({"checks": [{**MAPPED["checks"][0], "check_index": 2}]}, "exactly once"),
                ({"checks": [{**MAPPED["checks"][0], "invocations": [{**run, "entrypoint": "other.py"}]}]},
                 "entrypoint"),
                ({"checks": [{**MAPPED["checks"][0], "invocations": [{**run, "entrypoint": "../notes.py"}]}]},
                 "entrypoint"),
                ({"checks": [{**MAPPED["checks"][0], "invocations": [{**run, "stdout": []}]}]},
                 "stdout assertions"),
                ({"checks": [{**MAPPED["checks"][0], "invocations": [{**run, "command": "sh"}]}]},
                 "exactly"),
                ({"checks": [{**NOT_MAPPED["checks"][0], "reason": " "}]}, "needs a reason"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(RetryableAgentError, reason):
                parse_mapping(json.dumps(bad), 1, files)


class ManagedQAVerifyTests(TestCase):
    def test_a_passing_candidate_is_verified_between_implement_and_review(self):
        scripted = Scripted(GOOD)
        with sandboxed():
            state, stopped, revised, _ = deliver(scripted)
        self.assertIsNone(stopped)
        self.assertEqual(scripted.stages(), ["Product Lead", "Architect", "QA", "Implementer",
                                             "QA — QA Verify", "Reviewer"])
        result = state["qa_verify"]
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["candidate_digest"], candidate_digest(GOOD["files"]))
        run, = result["checks"][0]["invocations"]
        self.assertGreaterEqual(run["duration_seconds"], 0)
        self.assertEqual((run["command"], run["exit"], run["stdout"], run["problems"]),
                         (["python3", "notes.py", "add", "milk"], 0, "saved: milk\n", []))
        # The Implementer had the structured QA plan; the verifier saw names, not contents.
        request = json.loads(scripted.tasks("Implementer")[0].split("\n\n", 1)[1])
        self.assertEqual(request["qa_plan"], RUNNABLE_QA_PLAN)
        self.assertNotIn("prior_failure", request)
        verifier = scripted.tasks("QA — QA Verify")[0]
        self.assertIn('"candidate_files": ["notes.py"]', verifier)
        self.assertNotIn("saved: milk')", verifier)

    def test_a_failing_process_sends_its_real_result_back_to_the_implementer(self):
        scripted = Scripted(BROKEN, GOOD)
        with sandboxed():
            state, stopped, revised, _ = deliver(scripted)
        self.assertIsNone(stopped)
        self.assertEqual(revised, ["QA — QA Verify"])
        self.assertEqual(scripted.stages(), ["Product Lead", "Architect", "QA", "Implementer",
                                             "QA — QA Verify", "Implementer", "QA — QA Verify",
                                             "Reviewer"])
        retry_task = scripted.tasks("Implementer")[1]
        self.assertIn("review_feedback", retry_task)
        self.assertIn("exit 1, expected 0", retry_task)
        self.assertIn("BROKEN", retry_task)  # the process's own stderr
        self.assertEqual(state["proposal"], GOOD)

    def test_a_failure_without_revisions_stops_before_review(self):
        scripted = Scripted(BROKEN)
        with sandboxed():
            _, stopped, _, outputs = deliver(scripted, revise=False)
        self.assertIn("Changes required by QA — QA Verify", stopped)
        self.assertEqual(outputs["QA — QA Verify"]["verdict"], "CHANGES_REQUIRED")
        self.assertNotIn("Reviewer", scripted.stages())

    def test_checks_that_cannot_run_are_not_run_and_block_without_repairs(self):
        def must_not_run(*args, **kwargs):
            raise AssertionError("nothing may execute")

        for setup, mapping, reason in (
                (dict(available=False, process=must_not_run), MAPPED, "sandbox is not available"),
                (dict(shell="0", process=must_not_run), MAPPED, "LAB_AGENT_SHELL=0"),
                (dict(process=must_not_run), NOT_MAPPED, "Unsupported here: Needs a browser."),
        ):
            with self.subTest(reason=reason):
                scripted = Scripted(GOOD, GOOD, mapping=mapping)
                with sandboxed(**setup):
                    _, stopped, revised, outputs = deliver(scripted)
                self.assertIn("NOT_RUN", stopped)
                self.assertIn("Nothing was published", stopped)
                self.assertEqual(revised, [])  # no revision can fix it, so none is spent
                self.assertNotIn("Reviewer", scripted.stages())
                self.assertEqual(outputs["QA — QA Verify"]["candidate_digest"],
                                 candidate_digest(GOOD["files"]))
                check, = outputs["QA — QA Verify"]["checks"]
                self.assertEqual(check["status"], "NOT_RUN")
                self.assertIn(reason, check["reason"])

    def test_verification_digest_changes_with_candidate_and_freezes_input(self):
        from copy import deepcopy

        candidate = deepcopy(GOOD)
        original_digest = candidate_digest(candidate["files"])

        def mapping(*args, **kwargs):
            # A caller changing its source while verification runs must not
            # change what the host actually tests or what its digest describes.
            candidate["files"][0]["content"] = BROKEN["files"][0]["content"]
            return json.dumps(MAPPED)

        with sandboxed():
            result = verify(None, PLAN, DESIGN, QA_PLAN, candidate,
                            decide=mapping, profile=load_profiles()["qa"])
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["candidate_digest"], original_digest)
        self.assertNotEqual(result["candidate_digest"], candidate_digest(candidate["files"]))

    def test_the_host_shell_setting_never_runs_checks_outside_the_sandbox(self):
        with sandboxed(available=False, shell="host"), \
                patch("subprocess.run", side_effect=AssertionError("no host process")):
            _, stopped, _, _ = deliver(Scripted(GOOD))
        self.assertIn("NOT_RUN", stopped)

    def test_a_missing_python_runtime_is_not_run_not_a_failure(self):
        def no_python(argv, own, **kwargs):
            raise FileNotFoundError("python3 is not on the sandbox's PATH")

        with sandboxed(process=no_python):
            _, stopped, revised, outputs = deliver(Scripted(GOOD))
        self.assertIn("NOT_RUN", stopped)
        self.assertEqual(revised, [])
        self.assertIn("Python 3 could not start", outputs["QA — QA Verify"]["checks"][0]["reason"])

    def test_stop_during_an_invocation_prevents_the_next_invocation(self):
        from team_agents.agent_retry import RunStopped

        mapping = {"checks": [{**MAPPED["checks"][0], "invocations": [
            *MAPPED["checks"][0]["invocations"], invocation(["list"], "milk")]}]}
        launched = []

        def process(argv, scratch, **kwargs):
            if argv[-1] != "pass":
                launched.append(argv)
            return fake_process(argv, scratch, **kwargs)

        def check_stop():
            if launched:
                raise RunStopped("Stopped during QA.")

        with sandboxed(process=process), self.assertRaisesRegex(RunStopped, "Stopped during QA"):
            verify(None, PLAN, DESIGN, QA_PLAN, GOOD, decide=lambda *a, **kw: json.dumps(mapping),
                   profile=load_profiles()["qa"], check_stop=check_stop)
        self.assertEqual(len(launched), 1)

    def test_a_hung_process_fails_the_check(self):
        def hangs(argv, own, *, timeout, **kwargs):
            if argv[2:] == ["-S", "-c", "pass"]:
                return 0
            raise subprocess.TimeoutExpired(argv, timeout)

        with sandboxed(process=hangs):
            _, stopped, _, outputs = deliver(Scripted(GOOD), revise=False)
        self.assertIn("Changes required", stopped)
        self.assertEqual(outputs["QA — QA Verify"]["checks"][0]["invocations"][0]["problems"],
                         ["timed out after 10s"])


CONFIG_ONLY = {"files": [{"path": "config/settings.toml", "content": 'store = "books.json"\n'}]}
MALFORMED = {"files": [{"path": "notes.py", "content": "def add(:\n"}]}


def must_not_run(*args, **kwargs):
    raise AssertionError("nothing may execute")


class FeasibilityAndHandoffTests(TestCase):
    """Managed runs: QA Plan classifies its checks for this host before any code
    exists, and only a handoff with runnable Python source reaches QA Verify."""

    def test_unsupported_or_manual_checks_block_before_the_implementer(self):
        check = RUNNABLE_QA_PLAN["checks"][0]
        qa_plan = {"checks": [
            check,
            {**check, "name": "Reading list page", "feasibility": "unsupported_runtime",
             "feasibility_reason": "Needs a browser to open the reading list page."},
            {**check, "name": "Printed list sign-off", "feasibility": "manual_evidence",
             "feasibility_reason": "A person must check the printed reading list."}]}
        scripted = Scripted(GOOD, qa_plan=qa_plan)
        with sandboxed(process=must_not_run):
            _, stopped, revised, _ = deliver(scripted, retry="r")
        self.assertIn("Blocked before implementation", stopped)
        self.assertIn("Check 2 (criterion 1, Reading list page): needs a runtime this host does not "
                      "support: Needs a browser", stopped)
        self.assertIn("Check 3 (criterion 1, Printed list sign-off): needs manual evidence from a person",
                      stopped)
        self.assertNotIn("Check 1", stopped)
        # Not retried, not implemented, not verified.
        self.assertEqual(scripted.stages(), ["Product Lead", "Architect", "QA"])
        self.assertEqual(revised, [])

    def test_an_incomplete_handoff_is_retried_with_its_reason_before_qa_verify(self):
        for bad, reason in ((CONFIG_ONLY, "only: config/settings.toml"),
                            (MALFORMED, "notes.py does not parse as Python")):
            with self.subTest(reason=reason):
                scripted = Scripted(bad, GOOD)
                with sandboxed():
                    state, stopped, revised, _ = deliver(scripted, retry="r")
                self.assertIsNone(stopped)
                self.assertEqual(scripted.stages(), ["Product Lead", "Architect", "QA", "Implementer",
                                                     "Implementer", "QA — QA Verify", "Reviewer"])
                first, second = (json.loads(task.split("\n\n", 1)[1])
                                 for task in scripted.tasks("Implementer"))
                self.assertIn("Incomplete implementation handoff", second["prior_failure"])
                self.assertIn(reason, second["prior_failure"])
                del second["prior_failure"]
                self.assertEqual(second, first)  # the original requirements, unchanged
                self.assertEqual(state["qa_verify"]["verdict"], "PASS")  # real runs on the exact retry
                self.assertEqual(state["proposal"], GOOD)
                self.assertEqual(revised, [])

    def test_without_a_retry_an_incomplete_handoff_never_reaches_qa_verify(self):
        scripted = Scripted(CONFIG_ONLY)
        with sandboxed(process=must_not_run):
            _, stopped, _, outputs = deliver(scripted)
        self.assertIn("Stopped. Implementer not retried.", stopped)
        self.assertNotIn("QA — QA Verify", scripted.stages())
        self.assertNotIn("QA — QA Verify", outputs)

    def test_only_parseable_nonempty_python_counts_as_runnable_source(self):
        self.assertEqual(source_problems(GOOD), [])
        self.assertEqual(source_problems(BROKEN), [])  # it runs and fails: QA Verify judges that
        for bad in (CONFIG_ONLY, MALFORMED, {"files": [{"path": "main.py", "content": "# later\n"}]}):
            with self.subTest(bad=bad):
                self.assertTrue(source_problems(bad))

    def test_runtime_problems_are_reported_without_running_a_candidate(self):
        def no_python(argv, own, **kwargs):
            raise FileNotFoundError("python3 is not on the sandbox's PATH")

        for setup, reason in ((dict(available=False), "sandbox is not available"),
                              (dict(shell="0"), "LAB_AGENT_SHELL=0"),
                              (dict(process=no_python), "Python 3 could not start")):
            with self.subTest(reason=reason), sandboxed(**setup):
                self.assertIn(reason, runtime_problem())
        with sandboxed():
            self.assertIsNone(runtime_problem())


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class WebPublicationTests(TestCase):
    """Through start_run: only a candidate QA Verify passed is published."""

    def test_preflight_refuses_a_run_qa_verify_could_not_finish(self):
        from tests.test_webapp import _import_webapp
        webapp = _import_webapp()
        env = {"SMART_ROUTER_URL": "http://router.test", "SMART_ROUTER_API_KEY": "k"}
        with patch.dict(os.environ, env), patch.object(webapp.socket, "create_connection"), \
                sandboxed(available=False):
            self.assertIn("QA Verify cannot run on this host", webapp.operations_preflight())

    def run_web(self, scripted, tmp):
        from tests.test_webapp import _import_webapp
        from workflows.runner import Approval, Step
        webapp = _import_webapp()

        class Managed:
            def __init__(self, **_):
                pass

            def planning(self):
                return (Step("Plan", ("goal",), "team_plan", lambda _f, goal: team(), job="team_plan"),
                        Approval("team_plan", "approved_team", "Approve this team? [y/N] ", "No."))

            def approved_nodes(self, approved):
                return scripted.nodes(approved)

            preview = staticmethod(lambda plan: plan)

        self.addCleanup(webapp.run_state.update, io=None)
        with patch.object(webapp, "operations_preflight", return_value=None), \
                patch.object(webapp, "list_routes", return_value=[]), \
                patch.object(webapp, "ManagedRelease", Managed), \
                patch.dict(os.environ, {"LAB_AGENTS_HOME": str(Path(tmp) / "agents")}):
            self.assertEqual(webapp.start_run("g", autonomous=True, output_dir=tmp, keep_retrying=True),
                             (True, None))
            web = webapp.run_state["io"]
            deadline = time.monotonic() + 10
            while not web.done:
                self.assertLess(time.monotonic(), deadline, "timed out waiting for the run")
                time.sleep(0.01)
        run_dir, = (path.parent for path in Path(tmp).glob("*/workspace"))
        return web, run_dir

    def test_not_run_publishes_nothing(self):
        with TemporaryDirectory() as tmp, sandboxed(available=False):
            web, run_dir = self.run_web(Scripted(GOOD), tmp)
            self.assertEqual(web.outcome, "failed")
            self.assertTrue((run_dir / "draft" / "notes.py").exists())
            self.assertFalse((run_dir / "implementation").exists())
        self.assertTrue(any("NOT_RUN" in line for line in web.log))

    def test_a_revised_candidate_that_passes_is_published(self):
        with TemporaryDirectory() as tmp, sandboxed():
            web, run_dir = self.run_web(Scripted(BROKEN, GOOD), tmp)
            self.assertEqual(web.outcome, "completed", web.log[-5:])
            self.assertEqual((run_dir / "implementation" / "notes.py").read_text(),
                             GOOD["files"][0]["content"])


NOTES = """import json, sys
from pathlib import Path
store = Path("notes.json")
notes = json.loads(store.read_text()) if store.exists() else []
if sys.argv[1] == "add":
    notes.append(sys.argv[2])
    store.write_text(json.dumps(notes))
    print("saved:", sys.argv[2])
else:
    print("\\n".join(notes) if notes else "(empty)")
"""


@skipUnless(sys.platform == "darwin" and sandbox.available(), "needs the macOS sandbox")
class RealSandboxTests(TestCase):
    """Real processes: state persists within one check and never between checks."""

    plan = {**PLAN, "acceptance_criteria": ["A saved note is listed later.", "A new list is empty."]}
    qa_plan = {"checks": [{**QA_PLAN["checks"][0], "criterion_id": 1},
                          {**QA_PLAN["checks"][0], "criterion_id": 2, "name": "Starts empty"}]}
    mapping = {"checks": [
        {"check_index": 1, "supported": True, "reason": "",
         "invocations": [invocation(["add", "milk"], "saved: milk"), invocation(["list"], "milk", "equals")]},
        {"check_index": 2, "supported": True, "reason": "",
         "invocations": [invocation(["list"], "(empty)", "equals")]},
    ]}

    def verify(self, content):
        candidate = {"files": [{"path": "notes.py", "content": content}]}
        decide = lambda *args, **kwargs: json.dumps(self.mapping)
        with patch.dict(os.environ, {"LAB_AGENT_SHELL": "1"}):
            return verify(None, self.plan, DESIGN, self.qa_plan, candidate, decide=decide,
                          profile=load_profiles()["qa"])

    def test_a_working_cli_passes(self):
        result = self.verify(NOTES)
        self.assertEqual(result["verdict"], "PASS", json.dumps(result, indent=2))

    def test_a_broken_cli_fails_with_its_real_exit_code(self):
        result = self.verify(NOTES.replace('print("saved:", sys.argv[2])', "sys.exit(3)"))
        self.assertEqual(result["verdict"], "CHANGES_REQUIRED", json.dumps(result, indent=2))
        self.assertIn("exit 3, expected 0", result["checks"][0]["invocations"][0]["problems"])
        self.assertEqual(result["checks"][1]["status"], "PASS")

    def test_home_and_tmpdir_live_beside_the_exact_candidate(self):
        probe = ("import os\n"
                 "home, tmp = os.environ['HOME'], os.environ['TMPDIR']\n"
                 "kept = os.path.exists(os.path.join(home, 'h'))\n"
                 "open(os.path.join(home, 'h'), 'w').close()\n"
                 "open(os.path.join(tmp, 't'), 'w').close()\n"
                 "inside = any(p.startswith(os.getcwd() + os.sep) for p in (home, tmp))\n"
                 "print(sorted(os.listdir('.')), open('.tmp').read(), inside, kept)\n")
        candidate = {"files": [{"path": "notes.py", "content": probe},
                               {"path": ".tmp", "content": "mine"}]}
        mapping = {"checks": [{"check_index": 1, "supported": True, "reason": "", "invocations": [
            invocation([], "['.tmp', 'notes.py'] mine False False", "equals"),
            invocation([], "['.tmp', 'notes.py'] mine False True", "equals")]}]}
        with patch.dict(os.environ, {"LAB_AGENT_SHELL": "1"}):
            result = verify(None, self.plan, DESIGN, {"checks": self.qa_plan["checks"][:1]}, candidate,
                            decide=lambda *args, **kwargs: json.dumps(mapping),
                            profile=load_profiles()["qa"])
        self.assertEqual(result["verdict"], "PASS", json.dumps(result, indent=2))
