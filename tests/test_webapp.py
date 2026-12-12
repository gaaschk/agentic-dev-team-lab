import importlib.util
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch


def _import_webapp():
    # webapp replaces sys.stdout/stderr with tee wrappers at import time;
    # restore the originals right after so other tests aren't affected.
    real_stdout, real_stderr = sys.stdout, sys.stderr
    import webapp
    sys.stdout, sys.stderr = real_stdout, real_stderr
    return webapp


def delivery_nodes(coder="Implementer", reviewer="Reviewer", security=None):
    """What the writer keys on: each step's job and kind, not its display name."""
    from workflows.runner import Step
    nodes = [Step(coder, (), "proposal", None, job="implement"),
             Step(reviewer, ("proposal",), "review", None, job="review", kind="check")]
    if security:
        nodes.append(Step("Security Review", ("proposal",), "security_review", None,
                          job="security_review", kind="check"))
    return nodes


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class OperationsPreflightTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.operations_preflight = staticmethod(_import_webapp().operations_preflight)

    def test_reports_missing_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIn("Missing environment", self.operations_preflight())

    def test_reports_malformed_url_instead_of_crashing(self):
        env = {"SMART_ROUTER_URL": "router.example:443", "SMART_ROUTER_API_KEY": "key"}
        with patch.dict(os.environ, env, clear=True):
            self.assertIn("isn't a valid http(s) URL", self.operations_preflight())

    def test_reports_invalid_port_instead_of_crashing(self):
        env = {"SMART_ROUTER_URL": "http://example.com:notaport", "SMART_ROUTER_API_KEY": "key"}
        with patch.dict(os.environ, env, clear=True):
            self.assertIn("invalid port", self.operations_preflight())


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class StageDocumentWritingTests(TestCase):
    @classmethod
    def setUpClass(cls):
        webapp = _import_webapp()
        cls.write_stage_document = staticmethod(webapp.write_stage_document)
        cls.write_implementation_files = staticmethod(webapp.write_implementation_files)

    def test_deferred_stage_does_not_turn_a_dependency_into_a_second_failure(self):
        io = _import_webapp().WebIO()
        io.seed_stages(["Funding contract", "Servicing build"])
        io.start_stage("Funding contract")
        io.finish_stage("Funding contract", "No release ledger read.", ok=False)
        io.defer_stage("Servicing build", "Waiting for the Funding contract.")
        io.defer_stage("Web build", "Waiting for Servicing.")
        self.assertEqual([s["status"] for s in io.stages], ["failed", "deferred", "deferred"])
        self.assertIn("Waiting for the Funding contract.", io.stages[1]["html"])

    def test_failed_attempt_stays_distinct_until_same_stage_completes(self):
        web = _import_webapp()
        io = web.WebIO()
        io.start_stage("Repair")
        io.finish_stage("Repair", "First failure", ok=False)
        io.start_stage("Repair")
        with patch.object(web, "run_state", {"io": io}):
            client = web.app.test_client()
            earlier, current = client.get("/state").get_json()["stages"]
            self.assertNotEqual(earlier["attempt_id"], current["attempt_id"])
            self.assertNotIn("impact", earlier)
            io.finish_stage("Repair", "Later artifact", ok=True)
            recovered, result = client.get("/state").get_json()["stages"]
            self.assertEqual((recovered["impact"], recovered["status"], recovered["output"]),
                             ("superseded", "failed", "First failure"))
            self.assertEqual(result["attempt_id"], current["attempt_id"])
            self.assertEqual(result["output"], "Later artifact")

    def test_approval_identifies_latest_matching_attempt_not_the_first(self):
        from threading import Thread
        from time import monotonic, sleep
        web = _import_webapp()
        io = web.WebIO()
        for output, ok in (("previous", False), ("replacement", True)):
            io.start_stage("Review")
            io.finish_stage("Review", output, ok=ok)
        gate = Thread(target=io.prompt, args=("Approve the change?",), daemon=True)
        gate.start()
        until = monotonic() + 2
        while io.pending_prompt is None and monotonic() < until:
            sleep(.005)
        try:
            with patch.object(web, "run_state", {"io": io}):
                state = web.app.test_client().get("/state").get_json()
            self.assertEqual(state["pending_stage"], "Review")
            self.assertEqual(state["pending_stage_id"], state["stages"][-1]["attempt_id"])
        finally:
            io.answer_prompt(io.pending_id, "y")
            gate.join(2)

    def test_qa_retest_supersedes_failure_only_on_pass_and_retains_evidence(self):
        io = _import_webapp().WebIO()
        stages = [("Integration QA", False, False), ("Integration QA retest", False, True),
                  ("Integration QA retest 2", True, False)]
        for name, passed, not_run in stages:
            io.assign_orchestrator(name)
            io.start_stage(name)
            io.finish_stage(name, "host trace", ok=passed, not_run=not_run,
                            result={"checks": [{"reason": "Exact host observation"}]})
            if not passed:
                self.assertNotIn("impact", io.stage_snapshots()[0])
        first, unavailable, passed = io.stage_snapshots()
        self.assertEqual((first["status"], first["impact"]), ("failed", "superseded"))
        self.assertIn("Exact host observation", first["html"])
        self.assertEqual(unavailable["status"], "not_run")
        self.assertEqual(passed["status"], "done")

    def test_writes_markdown_and_json_for_a_dict_result(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            self.write_stage_document(run_dir, "Product Lead", {"release_goal": "Ship it."})
            self.assertIn("Ship it.", (run_dir / "product-lead.md").read_text())
            self.assertEqual(json.loads((run_dir / "product-lead.json").read_text()),
                              {"release_goal": "Ship it."})

    def test_writes_only_markdown_for_plain_text(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            self.write_stage_document(run_dir, "Stopped", "Stopped. Architect not called.")
            self.assertTrue((run_dir / "stopped.md").exists())
            self.assertFalse((run_dir / "stopped.json").exists())

    def test_materializes_proposed_files_under_implementation(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            result = {"files": [{"path": "src/app.py", "content": "print(1)"}]}
            self.write_implementation_files(run_dir, result, emit=lambda text: None)
            written = run_dir / "implementation" / "src" / "app.py"
            self.assertEqual(written.read_text(), "print(1)")

    def test_code_is_published_only_after_every_blocking_review_passes(self):
        webapp = _import_webapp()
        proposal = {"files": [{"path": "app.py", "content": "print(1)"}]}
        passed = {"verdict": "PASS", "blockers": []}
        changes = {"verdict": "CHANGES_REQUIRED", "blockers": []}
        for coder, reviewer in (("Implementer", "Reviewer"), ("Staff Engineer", "Independent Auditor")):
            for review, security, published in (
                    (passed, None, True), (changes, None, False),
                    (passed, "pass", True), (passed, "block", False), (changes, "pass", False)):
                with TemporaryDirectory() as tmp:
                    run_dir = Path(tmp)
                    io = webapp.WebIO()
                    nodes = delivery_nodes(coder, reviewer, security)
                    io.seed_stages([node.name for node in nodes])
                    write = webapp.make_output_writer(run_dir, io, None, nodes)
                    write(coder, proposal, "", True)
                    self.assertTrue((run_dir / "draft" / "app.py").exists())
                    self.assertFalse((run_dir / "implementation").exists())
                    write(reviewer, review, "", True)
                    if security == "pass":
                        self.assertFalse((run_dir / "implementation").exists())
                        write("Security Review", passed, "", True)
                    elif security == "block":
                        write("Security Review", None, "Blocked.", False)
                    self.assertEqual((run_dir / "implementation" / "app.py").exists(), published,
                                     (coder, review["verdict"], security))

    def test_team_plan_panel_shows_the_order_but_the_document_keeps_the_raw_plan(self):
        from workflows.runner import Step
        webapp = _import_webapp()
        plan = {"sdlc": "lean", "rationale": "Small."}
        nodes = [Step("Project Manager — team plan", ("goal",), "team_plan", None, job="team_plan")]
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            io = webapp.WebIO()
            io.seed_stages([nodes[0].name])
            io.start_stage(nodes[0].name)
            write = webapp.make_output_writer(run_dir, io, None, nodes,
                                              preview=lambda p: {"execution_order": ["row"], **p})
            write(nodes[0].name, plan, "rendered", True)
            self.assertIn("Execution Order", io.stages[0]["html"])
            saved = json.loads((run_dir / "project-manager-team-plan.json").read_text())
            self.assertEqual(saved, plan)

    def test_a_display_name_alone_never_publishes(self):
        webapp = _import_webapp()
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            write = webapp.make_output_writer(run_dir, webapp.WebIO())  # no job-keyed nodes
            write("Implementer", {"files": [{"path": "app.py", "content": "x"}]}, "", True)
            write("Reviewer", {"verdict": "PASS", "blockers": []}, "", True)
            self.assertFalse((run_dir / "draft").exists())
            self.assertFalse((run_dir / "implementation").exists())

    def test_the_team_gets_the_proposal_even_when_nothing_is_kept(self):
        webapp = _import_webapp()
        with TemporaryDirectory() as tmp:
            shared = Path(tmp).resolve()
            write = webapp.make_output_writer(None, webapp.WebIO(), shared, delivery_nodes())
            write("Implementer", {"files": [{"path": "app.py", "content": "x"}]}, "", True)
            self.assertEqual((shared / "proposal" / "app.py").read_text(), "x")

    def test_a_failed_document_write_does_not_lose_the_proposal(self):
        """Regression: publishing then crashed the run on a missing proposal."""
        webapp = _import_webapp()
        proposal = {"files": [{"path": "app.py", "content": "print(1)"}]}
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            io = webapp.WebIO()
            write = webapp.make_output_writer(run_dir, io, None, delivery_nodes())
            with patch.object(webapp, "write_stage_document", side_effect=OSError("disk full")):
                write("Implementer", proposal, "", True)
            write("Reviewer", {"verdict": "PASS", "blockers": []}, "", True)
            self.assertTrue((run_dir / "implementation" / "app.py").exists())

    def test_refuses_to_write_outside_the_run_directory(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            emitted = []
            result = {"files": [{"path": "../escape.py", "content": "x"}]}
            self.write_implementation_files(run_dir, result, emit=emitted.append)
            self.assertFalse((run_dir.parent / "escape.py").exists())
            self.assertTrue(any("unsafe" in text for text in emitted))

    def test_logs_and_continues_past_a_write_error_for_one_file(self):
        """Regression: a path that collides with an existing directory (or any
        other OSError) must not crash the run — skip that file, write the rest."""
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "implementation").mkdir()
            (run_dir / "implementation" / "blocked").mkdir()
            emitted = []
            result = {"files": [
                {"path": "blocked", "content": "x"},
                {"path": "ok.py", "content": "print(1)"},
            ]}
            self.write_implementation_files(run_dir, result, emit=emitted.append)
            self.assertTrue(any("Could not write" in text for text in emitted))
            self.assertEqual((run_dir / "implementation" / "ok.py").read_text(), "print(1)")


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class StartRunOutputErrorTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.webapp = _import_webapp()

    def test_a_disk_error_is_logged_and_does_not_stop_the_run(self):
        """Regression: on_output previously let an OSError from the filesystem
        writer propagate out of the workflow runner, aborting the whole run
        (and leaving io.done set with later stages never having run)."""
        webapp = self.webapp
        with TemporaryDirectory() as tmp, \
             patch.object(webapp, "write_stage_document", side_effect=OSError("disk full")):
            io = webapp.WebIO()
            io.seed_stages(["Product Lead"])
            io.start_stage("Product Lead")
            run_dir = Path(tmp) / "run"

            def on_output(name, result, rendered, ok):
                io.finish_stage(name, rendered, ok)
                if not run_dir:
                    return
                try:
                    if ok and result is not None:
                        webapp.write_stage_document(run_dir, name, result)
                except OSError as exc:
                    io.emit(f"[operations] Could not write output for {name}: {exc}")

            on_output("Product Lead", {"release_goal": "x"}, '{"release_goal": "x"}', True)
            self.assertTrue(any("Could not write output" in line for line in io.log))
            self.assertEqual(io.stages[0]["status"], "done")

    def test_failed_stage_output_is_still_written_to_disk(self):
        webapp = self.webapp
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            webapp.write_stage_document(run_dir, "Architect", "Stopped. Implementer not called.")
            self.assertIn("Stopped", (run_dir / "architect.md").read_text())

    def test_autonomous_retry_gate_is_decided_by_operations_not_a_human(self):
        webapp = self.webapp
        io = webapp.WebIO()
        io.emit("QA did not return clean JSON.")
        ops = type("Ops", (), {"stage_failed": lambda self, log: ("s" if log else "r")})()
        with patch.object(io, "prompt", side_effect=AssertionError("must not block")):
            self.assertEqual(webapp.make_retry_prompt(io, True, ops)("QA failed."), "s")
        with patch.object(io, "prompt", return_value="r") as human:
            self.assertEqual(webapp.make_retry_prompt(io, False, ops)("QA failed."), "r")
            human.assert_called_once()

    def test_run_record_keeps_whole_outputs_and_marks_any_cut(self):
        """Regression: outputs were silently cut at 1500 characters, so QA
        recorded criteria it never saw as uncovered."""
        webapp = self.webapp
        io = webapp.WebIO()
        io.seed_stages(["QA", "Implementer"])
        for name, output in (("QA", "x" * 5000 + "criterion 3"),
                             ("Implementer", "y" * (webapp.CONTEXT_LIMIT + 1))):
            io.start_stage(name)
            io.finish_stage(name, output, True)
        qa, implementer = (s["output"] for s in webapp.run_record(io)["stages"])
        self.assertTrue(qa.endswith("criterion 3"))
        self.assertIn("truncated", implementer)

    def test_output_dir_must_be_a_string(self):
        client = self.webapp.app.test_client()
        res = client.post("/start", json={"goal": "x", "output_dir": 123})
        self.assertEqual(res.status_code, 400)


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class RunningRevisionTests(TestCase):
    SHA = "a" * 40

    @classmethod
    def setUpClass(cls):
        cls.webapp = _import_webapp()

    def page(self, revision):
        with patch.object(self.webapp, "REVISION", revision):
            return self.webapp.app.test_client().get("/").get_data(as_text=True)

    def test_shows_the_captured_commit_and_a_compare_link(self):
        html = self.page({"sha": self.SHA, "modified": True})
        self.assertIn(f'title="{self.SHA}">{self.SHA[:12]}</code>', html)
        self.assertIn(f'href="{self.webapp.GITHUB_REPO}/compare/{self.SHA}...main"', html)
        self.assertIn("GitHub: Compare with main", html)
        self.assertIn("local tracked changes", html)
        self.assertNotIn("local tracked changes", self.page({"sha": self.SHA, "modified": False}))

    def test_shows_unknown_without_git(self):
        with patch.object(self.webapp.subprocess, "run", side_effect=FileNotFoundError("git")):
            revision = self.webapp.checkout_revision()
        self.assertEqual(revision, {"sha": None, "modified": None})
        html = self.page(revision)
        self.assertIn("unknown (Git unavailable)", html)
        self.assertNotIn("/compare/", html)

    def test_a_later_checkout_change_does_not_change_the_reported_revision(self):
        captured = self.webapp.REVISION
        moved = type("Done", (), {"returncode": 0, "stdout": "b" * 40})()
        with patch.object(self.webapp.subprocess, "run", return_value=moved) as git:
            html = self.webapp.app.test_client().get("/").get_data(as_text=True)
        git.assert_not_called()
        self.assertNotIn("b" * 12, html)
        if captured["sha"]:
            self.assertIn(captured["sha"][:12], html)


def _ops_decision(action, wait=0):
    return json.dumps({"tool": "decide", "path": "", "content": "", "command": "", "action": action,
                       "route": "", "wait_seconds": wait, "timeout_seconds": 60, "reason": "test"})


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class RetryLayeringTests(TestCase):
    """Count primary model calls through the real runtime composition, since
    testing each retry layer alone can't catch them multiplying."""

    @classmethod
    def setUpClass(cls):
        cls.webapp = _import_webapp()

    def setUp(self):
        patcher = patch.dict(os.environ, {"LAB_AGENTS_HOME": mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_stage(self, *, autonomous, failure, advisor=(), human=None):
        from workflows.runner import Step, run
        webapp = self.webapp
        counts = {"primary": 0, "primary_before_prompt": None}
        always = advisor if isinstance(advisor, str) else None
        advisor = [] if always else list(advisor)

        def ask(role, task, *, stage, **kwargs):
            if stage == "Operations":
                return always or advisor.pop(0)
            if stage.endswith(" memory"):
                return json.dumps({"tool": "decide", "path": "", "content": "", "command": "",
                                   "notes": ""})
            counts["primary"] += 1
            raise failure

        io = webapp.WebIO()
        if human:
            def prompt(text):
                counts["primary_before_prompt"] = counts["primary"]
                return human
            io.prompt = prompt
        _, team, retry = webapp.build_runtime(io, autonomous, ask=ask, sleep=lambda s: None)
        step = Step("QA", ("goal",), "out",
                    lambda _failure, goal: team("role", goal, stage="QA", model="m"),
                    auto_retryable=True)
        with self.assertRaises(SystemExit):
            run((step,), {"goal": "g"}, retry=retry, prompt=lambda t: "y", emit=io.emit)
        self.assertEqual(advisor, [], "every scripted operations decision should be used")
        return counts

    def test_interactive_503_reaches_the_human_after_one_call(self):
        from team_agents.agent_retry import RetryableAgentError
        counts = self.run_stage(autonomous=False, failure=RetryableAgentError("HTTP 503."), human="s")
        self.assertEqual(counts["primary_before_prompt"], 1)
        self.assertEqual(counts["primary"], 1)

    def test_interactive_timeout_keeps_the_single_scoped_retry(self):
        from team_agents.agent_retry import TransientTimeout
        counts = self.run_stage(autonomous=False, failure=TransientTimeout("slow."), human="s")
        self.assertEqual(counts["primary_before_prompt"], 2)

    def test_autonomous_retries_are_exactly_what_operations_decides(self):
        from team_agents.agent_retry import TransientTimeout
        counts = self.run_stage(autonomous=True, failure=TransientTimeout("slow."), advisor=[
            _ops_decision("retry"), _ops_decision("retry"), _ops_decision("give_up"),  # call level
            _ops_decision("give_up"),                                                  # stage gate
        ])
        self.assertEqual(counts["primary"], 3)

    def test_autonomous_stage_retry_does_not_stack_a_second_budget(self):
        from team_agents.agent_retry import RetryableAgentError
        counts = self.run_stage(autonomous=True, failure=RetryableAgentError("HTTP 503."), advisor=[
            _ops_decision("give_up"),   # call level, first stage attempt
            _ops_decision("retry"),     # stage gate: retry the stage
            _ops_decision("give_up"),   # call level, second stage attempt
            _ops_decision("give_up"),   # stage gate: stop
        ])
        self.assertEqual(counts["primary"], 2)

    def test_an_advisor_that_always_retries_is_stopped_by_the_run_wide_limit(self):
        """Regression: per-call and per-stage ceilings used to reset on every
        stage replay and compound (25 x 26 = 650 calls)."""
        from team_agents.agent_retry import TransientTimeout
        from team_agents.operations import MAX_FAILURES
        counts = self.run_stage(autonomous=True, failure=TransientTimeout("slow."),
                                advisor=_ops_decision("retry"))
        self.assertEqual(counts["primary"], MAX_FAILURES)


OPERATIONS_DOWN = "Operations: request timed out."


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class KeepRetryingAndStopTests(TestCase):
    """Keep retrying (the web UI default) and the Stop button, through the real
    runtime composition with a fake router."""

    @classmethod
    def setUpClass(cls):
        cls.webapp = _import_webapp()

    def setUp(self):
        patcher = patch.dict(os.environ, {"LAB_AGENTS_HOME": mkdtemp(), "LAB_AGENT_SHELL": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []

    def runtime(self, io, operations=None, sleep=lambda s: None):
        """Operations answers with `operations` (a decision), or is unavailable."""
        from team_agents.agent_retry import TransientTimeout

        def ask(role, task, *, stage, **kwargs):
            self.calls.append(stage)
            if stage == "Operations":
                if operations is None:
                    raise TransientTimeout(OPERATIONS_DOWN)
                return operations
            return "answer"
        _, team, retry = self.webapp.build_runtime(io, False, ask=ask, sleep=sleep,
                                                   keep_retrying=True)
        return team, retry

    def flaky(self, team, failures, seen):
        """A stage whose model call works but whose answer is invalid `failures` times."""
        from team_agents.agent_retry import RetryableAgentError

        def action(failure, goal):
            seen.append(failure)
            team("role", goal, stage="Plan", model="m")
            if len(seen) <= failures:
                raise RetryableAgentError("Project Manager did not return clean plan JSON.")
            return "plan"
        return action

    def wait_for(self, condition):
        import time
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out waiting")
            time.sleep(0.01)

    def run_in_thread(self, nodes, io, retry, prompt):
        import threading
        from workflows.runner import run
        outcome = {}

        def go():
            try:
                outcome["state"] = run(nodes, {"goal": "g"}, retry=retry, prompt=prompt, emit=io.emit)
            except SystemExit as exc:
                outcome["exit"] = exc
        thread = threading.Thread(target=go, daemon=True)
        thread.start()
        return thread, outcome

    def test_runtime_passes_adaptive_advisor_timeout_to_router(self):
        io = self.webapp.WebIO()
        ask = Mock(return_value=_ops_decision("keep"))
        ops, _, _ = self.webapp.build_runtime(io, True, ask=ask)
        self.assertEqual(ops.think({"situation": "slow_success"})["action"], "keep")
        self.assertEqual(ask.call_args.kwargs["stage"], "Operations")
        self.assertEqual(ask.call_args.kwargs["timeout"], 60)

    def test_an_invalid_plan_is_retried_alone_even_with_operations_unavailable(self):
        from workflows.runner import Approval, Step, run
        io, waits, seen = self.webapp.WebIO(), [], []
        team, retry = self.runtime(io, sleep=waits.append)
        nodes = (Step("Brief", ("goal",), "brief",
                      lambda _f, goal: team("role", goal, stage="Brief", model="m")),
                 Step("Plan", ("brief",), "plan", self.flaky(team, 2, seen)),
                 Approval("plan", "approved", "Approve this plan? [y/N] ", "Rejected."))
        # Approval gates stay manual; no retry reaches a person.
        with patch.object(io, "prompt", side_effect=AssertionError("must not ask")):
            state = run(nodes, {"goal": "g"}, retry=retry, prompt=lambda text: "y", emit=io.emit)
        self.assertEqual(state["approved"], "plan")
        self.assertEqual(self.calls.count("Brief"), 1)
        self.assertEqual(self.calls.count("Plan"), 3)
        self.assertIn("Operations", self.calls)
        self.assertIsNone(seen[0])
        self.assertIn("clean plan JSON", str(seen[1]))  # retried with its failure feedback
        self.assertEqual(waits, [5, 10])

    def test_rejection_and_policy_blockers_still_stop_without_a_retry(self):
        from workflows.runner import Approval, Step, run

        def blocked(_failure, goal):
            raise SystemExit("Blocked by the security review.")
        for node, message in ((Approval("goal", "approved", "Approve? [y/N] ", "Rejected."), "Rejected."),
                              (Step("Security Review", ("goal",), "out", blocked), "Blocked")):
            io = self.webapp.WebIO()
            _, retry = self.runtime(io)
            with self.assertRaises(SystemExit) as stopped:
                run((node,), {"goal": "g"}, retry=retry, prompt=lambda text: "n", emit=io.emit)
            self.assertIn(message, str(stopped.exception))
            self.assertNotIn("Operations", self.calls)

    def test_the_run_wide_limits_still_end_a_run_that_keeps_failing(self):
        from team_agents.operations import MAX_FAILURES
        from workflows.runner import Step, run
        # Unavailable: backoff 5+10+20+40+80+120*14 reaches the 1800s limit on failure 19.
        for operations, attempts in ((_ops_decision("retry"), MAX_FAILURES), (None, 19)):
            io, seen = self.webapp.WebIO(), []
            team, retry = self.runtime(io, operations)
            with self.assertRaises(SystemExit):
                run((Step("Plan", ("goal",), "plan", self.flaky(team, 10 ** 6, seen)),),
                    {"goal": "g"}, retry=retry, prompt=lambda text: "y", emit=io.emit)
            self.assertEqual(len(seen), attempts)  # failures cap, then the backoff time cap
            self.assertTrue(any("recovery limit reached" in line for line in io.log))

    def test_stop_wakes_a_waiting_approval_and_nothing_after_it_runs(self):
        from team_agents.agent_retry import RunStopped
        from workflows.runner import Approval, Step
        io = self.webapp.WebIO()
        team, retry = self.runtime(io)
        nodes = (Approval("goal", "approved", "Approve this plan? [y/N] ", "Rejected."),
                 Step("Next", ("approved",), "out",
                      lambda _f, goal: team("role", goal, stage="Next", model="m")))
        thread, outcome = self.run_in_thread(nodes, io, retry,
                                             self.webapp.make_approval_prompt(io, False))
        self.wait_for(lambda: io.pending_prompt is not None)
        self.assertTrue(io.request_stop(io.run_id))
        thread.join(5)
        self.assertIsInstance(outcome.get("exit"), RunStopped)
        self.assertEqual(self.calls, [])

    def test_stop_cuts_a_retry_wait_short(self):
        from team_agents.agent_retry import RunStopped
        from workflows.runner import Step
        io, seen = self.webapp.WebIO(), []
        team, retry = self.runtime(io, _ops_decision("retry", wait=120), sleep=io.pause)
        thread, outcome = self.run_in_thread(
            (Step("Plan", ("goal",), "plan", self.flaky(team, 10 ** 6, seen)),), io, retry, None)
        self.wait_for(lambda: any("Retrying the stage in 120s" in line for line in io.log))
        io.request_stop(io.run_id)
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome.get("exit"), RunStopped)
        self.assertEqual(len(seen), 1)

    def test_stop_during_a_model_call_starts_nothing_after_it_and_skips_reflection(self):
        from team_agents.workbench import agent_stages
        from workflows.runner import Approval, Step
        webapp = self.webapp
        stage = sorted(agent_stages())[0]  # a real agent, so it would reflect

        def ask_role(role, task, *, stage, **kwargs):
            self.calls.append(stage)
            io = webapp.run_state["io"]
            io.request_stop(io.run_id)  # pressed while this request is in flight
            return "plan"

        class Managed:
            def __init__(self, *, decide, **_):
                self.decide = decide

            def planning(self):
                return (Step("Plan", ("goal",), "team_plan",
                             lambda _f, goal: self.decide("role", goal, stage=stage, model="m"),
                             job="team_plan"),
                        Approval("team_plan", "approved_team", "Approve this team? [y/N] ", "No."))

            def approved_nodes(self, _team):
                raise AssertionError("delivery must not start")

            preview = staticmethod(lambda plan: plan)

        self.addCleanup(webapp.run_state.update, io=None)
        with TemporaryDirectory() as tmp, \
                patch.object(webapp, "operations_preflight", return_value=None), \
                patch.object(webapp, "list_routes", return_value=[]), \
                patch.object(webapp, "ask_role", ask_role), \
                patch.object(webapp, "ManagedRelease", Managed):
            self.assertEqual(webapp.start_run("g", output_dir=tmp, keep_retrying=True), (True, None))
            io = webapp.run_state["io"]
            self.wait_for(lambda: io.done)
            self.assertEqual(list(Path(tmp).glob("*/*.md")), [])  # no stage output written
        self.assertEqual(self.calls, [stage])
        self.assertEqual(io.stages[0]["status"], "failed")
        self.assertIn("Stopped by request", io.log[-1])
        self.assertFalse(any("recording lessons" in line for line in io.log))
        self.assertEqual(io.outcome, "stopped")
        client = webapp.app.test_client()
        self.assertEqual(client.get("/state").get_json()["stopping"], True)

    def managed(self, stage, delivery):
        """A ManagedRelease whose plan is decided by `stage` and whose approved
        team runs the `delivery(decide)` nodes."""
        from workflows.runner import Approval, Step

        class Managed:
            def __init__(self, *, decide, **_):
                self.decide = decide

            def planning(self):
                return (Step("Plan", ("goal",), "team_plan",
                             lambda _f, goal: self.decide("role", goal, stage=stage, model="m"),
                             job="team_plan"),
                        Approval("team_plan", "approved_team", "Approve this team? [y/N] ", "No."))

            def approved_nodes(self, _team):
                return delivery(self.decide)

            preview = staticmethod(lambda plan: plan)
        return Managed

    def start_recorded_run(self, tmp, managed, ask_role, autonomous=True, during=None):
        """Run start_run end to end with local history in tmp; wait for it to end.
        `during(io)` runs while the run is live, e.g. to answer the browser's prompts."""
        from team_agents.project_history import ProjectHistory
        webapp = self.webapp
        self.addCleanup(webapp.run_state.update, io=None)
        with patch.object(webapp, "operations_preflight", return_value=None), \
                patch.object(webapp, "list_routes", return_value=[]), \
                patch.object(webapp, "ask_role", ask_role), \
                patch.object(webapp, "ManagedRelease", managed), \
                patch.object(webapp, "project_history", ProjectHistory(Path(tmp) / "history.sqlite3")):
            self.assertEqual(webapp.start_run("g", autonomous=autonomous, output_dir=tmp,
                                              keep_retrying=True, record=True), (True, None))
            io = webapp.run_state["io"]
            if during:
                during(io)
            self.wait_for(lambda: io.done and webapp.project_history.get(io.run_id)["status"] != "running")
            return io, webapp.project_history.get(io.run_id)["status"]

    def test_an_incompletely_staged_revision_is_never_reviewed_or_published(self):
        from workflows.runner import Step
        reviews = []
        good = {"files": [{"path": "app.py", "content": "print(1)"}]}
        revised = {"files": [{"path": "app.py", "content": "print(2)"},
                             {"path": "extra.py", "content": "x"}]}
        proposals = [good, revised]
        write_text = Path.write_text

        def fail_staging_only(path, *args, **kwargs):
            if path.name == "extra.py" and path.parent.name == "proposal":
                raise OSError("simulated review copy write error")
            return write_text(path, *args, **kwargs)

        def review(_failure, proposal):
            reviews.append(proposal)
            if proposal == good:
                return {"verdict": "CHANGES_REQUIRED", "blockers": ["fix it"]}
            return {"verdict": "PASS", "blockers": []}

        def delivery(_decide):
            return (Step("Implementer", ("goal",), "proposal",
                         lambda _f, goal, feedback=None: proposals.pop(0), job="implement"),
                    Step("Reviewer", ("proposal",), "review", review, job="review", kind="check"))

        with TemporaryDirectory() as tmp, patch.object(Path, "write_text", fail_staging_only):
            io, status = self.start_recorded_run(tmp, self.managed("Plan", delivery),
                                                 lambda role, task, *, stage, **kw: "plan")
            run_dir, = (path.parent for path in Path(tmp).glob("*/workspace"))
            self.assertEqual(reviews, [good])  # the incomplete revision was never reviewed
            self.assertFalse((run_dir / "workspace" / "proposal").exists())  # no stale copy either
            self.assertFalse((run_dir / "implementation").exists())
            self.assertEqual((run_dir / "draft-2" / "extra.py").read_text(), "x")
            self.assertEqual(list((run_dir / "workspace").glob(".proposal-*")), [])
        self.assertTrue(any("Could not stage the proposal" in line for line in io.log))
        self.assertEqual((io.outcome, status), ("failed", "failed"))

    def pm_gate_delivery(self, proposals, reviews):
        """Implement, the real host check, a real Project Manager gate on its
        result, then review: the composed shape of a rehearsed migration."""
        from examples.sdlc_fixtures import MIGRATION_CHECKER
        from workflows.managed import _node
        from workflows.runner import Step

        def composed(sid, kind, inputs):
            return _node({"id": sid, "type": kind, "pattern": "rehearsed_migration", "task": "Do it.",
                          "inputs": inputs}, decide=None, review=None, roster=None,
                         checker=MIGRATION_CHECKER, budget_note="")

        def review(_failure, proposal):
            reviews.append(proposal)
            return {"verdict": "PASS", "blockers": []}

        return lambda _decide: (
            Step("Implementer", ("goal",), "proposal",
                 lambda _f, goal, feedback=None: proposals.pop(0), job="implement"),
            composed("rehearsal", "check", ["proposal"]),
            composed("signoff", "gate", ["rehearsal"]),
            Step("Reviewer", ("proposal",), "review", review, job="review", kind="check"))

    def test_manual_pm_gate_waits_and_rejects_and_autonomous_runs_it_without_asking(self):
        from examples.sdlc_fixtures import MAPPING
        from tests.test_composed_sdlc import GOOD_MAPPING, WRONG_MAPPING
        gate = "PM gate signoff: accept rehearsal? [y/N] "
        plan = lambda role, task, *, stage, **kw: "plan"
        client = self.webapp.app.test_client()

        def click(io, prompt, value):
            self.wait_for(lambda: io.pending_prompt == prompt)
            self.assertTrue(client.post("/answer", json={"run_id": io.run_id, "prompt_id": io.pending_id,
                                                         "value": value}).get_json()["ok"])

        def manual_person(io):
            click(io, "Approve this team? [y/N] ", "y")
            self.wait_for(lambda: io.pending_prompt == gate)
            self.assertFalse(io.done)  # the run waits on the person
            click(io, gate, "n")

        reviews = []
        with TemporaryDirectory() as tmp:
            io, status = self.start_recorded_run(
                tmp, self.managed("Plan", self.pm_gate_delivery([GOOD_MAPPING], reviews)), plan,
                autonomous=False, during=manual_person)
            self.assertEqual(list(Path(tmp).glob("*/implementation")), [])
        self.assertEqual(reviews, [])
        self.assertTrue(any("Stopped at gate signoff" in line for line in io.log))
        self.assertEqual((io.outcome, status), ("rejected", "rejected"))

        # Autonomous: no prompt opens, but the failing check still forces a revision.
        reviews = []
        with TemporaryDirectory() as tmp, \
                patch.object(self.webapp.WebIO, "prompt", side_effect=AssertionError("asked a person")):
            io, status = self.start_recorded_run(
                tmp, self.managed("Plan", self.pm_gate_delivery([WRONG_MAPPING, GOOD_MAPPING], reviews)),
                plan)
            published, = Path(tmp).glob(f"*/implementation/{MAPPING}")
            self.assertEqual(published.read_text(), GOOD_MAPPING["files"][0]["content"])
        self.assertEqual(reviews, [GOOD_MAPPING])  # the wrong mapping never got past the check
        self.assertTrue(any("migration rehearsal retest requested changes" in line for line in io.log))
        self.assertTrue(any(f"[autonomous] approved without asking: {gate.strip()}" in line
                            for line in io.log))
        self.assertEqual((io.outcome, status), ("completed", "completed"))

    def test_stop_during_lessons_after_delivery_still_reports_completed(self):
        from team_agents.workbench import agent_stages
        from workflows.runner import Step
        webapp = self.webapp
        stage = sorted(agent_stages())[0]  # a real agent, so it reflects

        def ask_role(role, task, *, stage, **kwargs):
            self.calls.append(stage)
            if stage.endswith(" memory"):  # recording lessons
                io = webapp.run_state["io"]
                io.request_stop(io.run_id)
            return "plan"

        def delivery(_decide):
            return (Step("Implementer", ("goal",), "proposal",
                         lambda _f, goal: {"files": [{"path": "app.py", "content": "x"}]},
                         job="implement"),
                    Step("Reviewer", ("proposal",), "review",
                         lambda _f, proposal: {"verdict": "PASS", "blockers": []},
                         job="review", kind="check"))

        with TemporaryDirectory() as tmp, patch.dict("os.environ", {"LAB_AGENT_MEMORY": "full"}):
            io, status = self.start_recorded_run(tmp, self.managed(stage, delivery), ask_role)
            run_dir, = (path.parent for path in Path(tmp).glob("*/workspace"))
            self.assertEqual((run_dir / "implementation" / "app.py").read_text(), "x")
        self.assertIn(f"{stage} memory", self.calls)  # Stop was pressed during reflection
        self.assertTrue(io.stop_event.is_set())
        self.assertEqual((io.outcome, status), ("completed", "completed"))
        self.assertEqual(webapp.app.test_client().get("/state").get_json()["outcome"], "completed")

    def test_lean_memory_skips_lessons_after_a_completed_run(self):
        from team_agents.workbench import agent_stages
        from workflows.runner import Step
        webapp = self.webapp
        stage = sorted(agent_stages())[0]

        def ask_role(role, task, *, stage, **kwargs):
            self.calls.append(stage)
            return "plan"

        def delivery(_decide):
            return (Step("Implementer", ("goal",), "proposal",
                         lambda _f, goal: {"files": [{"path": "app.py", "content": "x"}]},
                         job="implement"),
                    Step("Reviewer", ("proposal",), "review",
                         lambda _f, proposal: {"verdict": "PASS", "blockers": []},
                         job="review", kind="check"))

        with TemporaryDirectory() as tmp, patch.dict("os.environ", {"LAB_AGENT_MEMORY": "lean"}):
            io, status = self.start_recorded_run(tmp, self.managed(stage, delivery), ask_role)
        self.assertEqual((io.outcome, status), ("completed", "completed"))
        self.assertNotIn(f"{stage} memory", self.calls)
        self.assertTrue(any("record lessons only after runs that don't complete" in line
                            for line in io.log))

    def test_a_stale_stop_cannot_stop_another_run(self):
        webapp = self.webapp
        self.addCleanup(webapp.run_state.update, io=None)
        old, current = webapp.WebIO(), webapp.WebIO()
        webapp.run_state["io"] = current
        client = webapp.app.test_client()
        self.assertEqual(client.post("/stop", json={"run_id": old.run_id}).status_code, 409)
        self.assertFalse(current.stop_event.is_set())
        self.assertEqual(client.post("/stop", json={"run_id": current.run_id}).status_code, 200)
        self.assertTrue(current.stop_event.is_set())
