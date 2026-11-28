import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from team_agents import sandbox
from team_agents.workbench import Team, record_test_run


def step(tool, path="", content="", notes=""):
    return json.dumps({"tool": tool, "path": path, "content": content, "command": "", "notes": notes})


class FakeDecide:
    """Answers memory steps from a script, and final answers with 'final'."""

    def __init__(self, memory_steps):
        self.memory_steps = list(memory_steps)
        self.calls = []

    def __call__(self, role, task, *, stage, **kwargs):
        self.calls.append((stage, task, kwargs))
        if stage.endswith(" memory"):
            return self.memory_steps.pop(0)
        return "final"


class TeamTests(TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        patcher = patch.dict(os.environ, {"LAB_AGENTS_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("product-lead", "architect", "qa", "implementer", "reviewer"):
            (Path(self.home) / name).mkdir()
            (Path(self.home) / name / "memory.md").write_text("")

    def test_agent_reads_memory_and_its_notes_reach_the_final_task(self):
        (Path(self.home) / "architect" / "lessons.md").write_text("Keep designs to one module.")
        decide = FakeDecide([step("read_file", path="lessons.md"),
                             step("decide", notes="Prefer a single module.")])
        team = Team(decide, emit=lambda t: None, shell=False)
        self.assertEqual(team("role", "Design it.", stage="Architect", model="m"), "final")
        memory_task = json.loads(decide.calls[1][1])
        self.assertIn("one module", memory_task["observations"][0]["result"])
        self.assertIn("Prefer a single module.", decide.calls[-1][1])

    def test_memory_check_runs_once_per_stage_even_on_retry(self):
        decide = FakeDecide([step("decide", notes="n")])
        team = Team(decide, emit=lambda t: None, shell=False)
        team("role", "t", stage="QA", model="m")
        team("role", "t", stage="QA", model="m")
        self.assertEqual([c[0] for c in decide.calls], ["QA memory", "QA", "QA"])

    def test_tool_choice_calls_are_passed_through_untouched(self):
        decide = FakeDecide([])
        team = Team(decide, emit=lambda t: None, shell=False)
        team("role", "t", stage="Architect tool choice", model="m")
        self.assertEqual(decide.calls, [("Architect tool choice", "t", {"model": "m"})])

    def test_reflection_writes_lessons_to_each_agents_own_memory(self):
        decide = FakeDecide([
            step("decide"),
            step("write_file", path="memory.md", content="Plan was approved."),
            step("decide"),
        ])
        team = Team(decide, emit=lambda t: None, shell=False)
        team("role", "t", stage="Product Lead", model="m")
        team.reflect({"stages": [{"name": "Product Lead", "status": "done"}]})
        self.assertEqual((Path(self.home) / "product-lead" / "memory.md").read_text(),
                         "Plan was approved.")

    def test_a_failing_memory_check_does_not_block_the_agent(self):
        def decide(role, task, *, stage, **kwargs):
            if stage.endswith(" memory"):
                raise SystemExit("router down")
            return "final"
        log = []
        team = Team(decide, emit=log.append, shell=False)
        self.assertEqual(team("role", "t", stage="Reviewer", model="m"), "final")
        self.assertTrue(any("Skipped memory check" in line for line in log))

    def test_one_memory_failure_turns_memory_off_for_the_run(self):
        memory_calls = []

        def decide(role, task, *, stage, **kwargs):
            if stage.endswith(" memory"):
                memory_calls.append((stage, kwargs.get("timeout")))
                raise SystemExit("recovery gave up")
            return "final"

        team = Team(decide, emit=lambda t: None, shell=False)
        for stage in ("Product Lead", "Architect", "QA"):
            self.assertEqual(team("role", "t", stage=stage, model="m"), "final")
        team.reflect({})
        self.assertEqual(memory_calls, [("Product Lead memory", 90)])

    def test_reflection_that_writes_nothing_is_reported(self):
        decide = FakeDecide([step("decide")] * 9)  # never writes, until the step cap
        log = []
        team = Team(decide, emit=log.append, shell=False)
        team("role", "t", stage="QA", model="m")
        team.reflect({})
        self.assertIn("[QA] Recorded nothing to memory this run.", log)
        reflect_format = decide.calls[-1][2]["response_format"]["json_schema"]["schema"]
        self.assertNotIn("notes", reflect_format["properties"])

    def test_a_failed_write_does_not_count_as_recorded_memory(self):
        decide = FakeDecide([step("decide"),
                             step("write_file", path="../escape.md", content="lost")]
                            + [step("decide")] * 7)
        log = []
        team = Team(decide, emit=log.append, shell=False)
        team("role", "t", stage="QA", model="m")
        team.reflect({})
        self.assertIn("[QA] Recorded nothing to memory this run.", log)

    def test_an_agent_with_no_memory_yet_answers_straight_away(self):
        (Path(self.home) / "qa" / "memory.md").unlink()
        decide = FakeDecide([])
        team = Team(decide, emit=lambda t: None, shell=False)
        team("role", "t", stage="QA", model="m")
        self.assertEqual([c[0] for c in decide.calls], ["QA"])
        self.assertIn("QA", team.notes)  # it still records lessons when the run ends

    def test_the_shell_tool_is_only_offered_when_the_shell_is_on(self):
        for shell in (False, True):
            decide = FakeDecide([step("decide")])
            Team(decide, emit=lambda t: None, shell=shell)("role", "t", stage="QA", model="m")
            schema = decide.calls[0][2]["response_format"]["json_schema"]["schema"]
            self.assertEqual("run_command" in schema["properties"]["tool"]["enum"], shell)

    def test_an_agent_cannot_finish_reflecting_before_it_has_saved_something(self):
        """Regression: in a live run four of five agents decided at once."""
        decide = FakeDecide([step("decide"), step("decide"),
                             step("write_file", path="memory.md", content="lesson"),
                             step("decide")])
        log = []
        team = Team(decide, emit=log.append, shell=False)
        team("role", "t", stage="QA", model="m")
        team.reflect({})
        self.assertEqual((Path(self.home) / "qa" / "memory.md").read_text(), "lesson")
        self.assertNotIn("[QA] Recorded nothing to memory this run.", log)
        offered = ["decide" in c[2]["response_format"]["json_schema"]["schema"]["properties"]
                   ["tool"]["enum"] for c in decide.calls if c[0] == "QA memory"]
        self.assertEqual(offered, [True, False, False, True])  # preparation may decide at once

    def test_the_test_record_always_reaches_later_agents(self):
        """Even with memory off, an agent is told whether the code was tested."""
        decide = FakeDecide([])
        team = Team(decide, emit=lambda t: None, shell=False)
        team.memory_down = True
        team.record_proposal({"files": [{"path": "test_app.py", "content": ""}]})
        team("role", "t", stage="Reviewer", model="m")
        self.assertIn("exact proposed files: not run (it needs the sandboxed shell).",
                      decide.calls[-1][1])

    def test_the_host_never_runs_proposed_code_outside_the_sandbox(self):
        files = [{"path": "test_app.py", "content": ""}]
        with patch("team_agents.sandbox.run") as run:
            for shell in (False, "host"):
                self.assertIn("not run", record_test_run(files, shell))
            self.assertIn("no Python test files", record_test_run(
                [{"path": "app.py", "content": ""}], "sandbox"))
            self.assertIn("unsafe file path", record_test_run(
                files + [{"path": "../x", "content": ""}], "sandbox"))
            run.assert_not_called()

    def test_launch_failures_and_timeouts_are_recorded_as_such(self):
        files = [{"path": "test_app.py", "content": ""}]
        for error, status in ((OSError("no sandbox"), "infrastructure failure"),
                              (subprocess.TimeoutExpired("x", 60), "timed out")):
            with patch("team_agents.sandbox.run", side_effect=error):
                self.assertIn(status, record_test_run(files, "sandbox"))

    @skipUnless(sandbox.available(), "needs the macOS sandbox")
    def test_editing_the_shared_copy_cannot_change_what_was_tested(self):
        """The verdict's evidence applies to the bytes that get published."""
        shared = Path(self.home) / "run"
        (shared / "proposal").mkdir(parents=True)
        failing = ("import unittest\nclass T(unittest.TestCase):\n"
                   "    def test_it(self):\n        self.fail('as proposed')\n")
        proposal = {"files": [{"path": "test_app.py", "content": failing}]}
        (shared / "proposal" / "test_app.py").write_text("# a teammate made it pass\n")
        decide = FakeDecide([step("decide")])
        team = Team(decide, emit=lambda t: None, shell="sandbox", shared=shared)
        team.record_proposal(proposal)
        team("role", "t", stage="Reviewer", model="m")
        final = decide.calls[-1][1]
        self.assertIn("completed with exit status 1", final)
        self.assertIn("as proposed", final)
