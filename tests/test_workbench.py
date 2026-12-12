import json
import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from team_agents.workbench import FRESH_COPY, Team, Workbench, used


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

    def test_an_agent_must_run_the_proposed_code_before_answering(self):
        shared = Path(self.home) / "run"
        shared.mkdir()
        command = json.dumps({"tool": "run_command", "path": "", "content": "",
                              "command": "echo under-test; exit 3", "notes": ""})
        decide = FakeDecide([step("decide", notes="advice"),            # before any code
                             step("decide"), command,                    # once code exists
                             step("decide", notes="tests fail")])
        team = Team(decide, emit=lambda t: None, shell="host", shared=shared)
        team("role", "t", stage="QA Lead", model="m")
        (shared / "proposal").mkdir()
        team("role", "t", stage="QA Lead", model="m")
        team("role", "t", stage="QA Lead", model="m")  # a retry reuses the check
        offered = ["decide" in c[2]["response_format"]["json_schema"]["schema"]["properties"]
                   ["tool"]["enum"] for c in decide.calls if c[0] == "QA Lead memory"]
        self.assertEqual(offered, [True, False, False, True])
        final = decide.calls[-1][1]
        self.assertIn("tests fail", final)
        self.assertIn("$ echo under-test; exit 3\nexit 3", final)

    def test_nothing_has_to_be_run_with_the_shell_off(self):
        shared = Path(self.home) / "run"
        (shared / "proposal").mkdir(parents=True)
        decide = FakeDecide([step("decide")])
        Team(decide, emit=lambda t: None, shell=False, shared=shared)(
            "role", "t", stage="Reviewer", model="m")
        self.assertEqual([c[0] for c in decide.calls], ["Reviewer memory", "Reviewer"])

    def test_the_copy_under_test_is_fresh_even_in_a_used_workspace(self):
        """Regression: copying over an earlier run's copy tested stale files."""
        shared = Path(self.home) / "run"
        (shared / "proposal").mkdir(parents=True)
        (shared / "proposal" / "app.py").write_text("new")
        stale = Path(self.home) / "qa" / "under-test"
        stale.mkdir()
        (stale / "old.py").write_text("old")
        bench = Workbench(Path(self.home) / "qa", shell="host", shared=shared)
        ok, result = bench.run_tool({"tool": "run_command", "command": FRESH_COPY})
        self.assertEqual((ok, result), (True, "exit 0\n"))
        self.assertEqual([p.name for p in stale.iterdir()], ["app.py"])

    def test_only_a_command_that_exercises_the_copy_counts(self):
        """Regression: in a live run a blank command and a missing `python`
        both counted as having run the code."""
        def seen(command, result="exit 0\n", ok=True):
            return [{"tool": "run_command", "input": command, "ok": ok, "result": result}]

        for command, result in (("", "exit 0\n"), ("ls", "exit 0\n"), (FRESH_COPY, "exit 0\n"),
                                ("cd under-test && python -m unittest", "exit 127\nnot found")):
            self.assertFalse(used(seen(command, result), "run_command"), command)
        for command, result in (("cd under-test && python3 -m unittest", "exit 1\nFAILED"),
                                (FRESH_COPY + " && cd under-test && python3 app.py", "exit 0\n")):
            self.assertTrue(used(seen(command, result), "run_command"), command)
        bench = Workbench(Path(self.home) / "qa", shell="host")
        self.assertFalse(bench.run_tool({"tool": "run_command", "command": "  "})[0])
        command = "cd under-test; sleep 5"
        with patch("team_agents.workbench.COMMAND_TIMEOUT", 0.2):
            ok, result = bench.run_tool({"tool": "run_command", "command": command})
        self.assertFalse(ok)
        self.assertTrue(used(seen(command, result, ok), "run_command"))


class MemoryModeTests(TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        patcher = patch.dict(os.environ, {"LAB_AGENTS_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)
        (Path(self.home) / "architect").mkdir()
        (Path(self.home) / "architect" / "lessons.md").write_text("Keep designs to one module.")

    def test_setting(self):
        from team_agents.workbench import memory_mode
        self.assertEqual(memory_mode({}), "lean")
        self.assertEqual(memory_mode({"LAB_AGENT_MEMORY": " FULL "}), "full")
        self.assertEqual(memory_mode({"LAB_AGENT_MEMORY": "off"}), "off")
        with self.assertRaisesRegex(ValueError, "LAB_AGENT_MEMORY"):
            memory_mode({"LAB_AGENT_MEMORY": "some"})
        with patch.dict(os.environ, {"LAB_AGENT_MEMORY": "full"}):
            self.assertEqual((Team(FakeDecide([]), emit=print).max_steps), 8)

    def test_lessons_follow_the_mode(self):
        for mode, after_success, after_failure in (("full", True, True), ("lean", False, True),
                                                   ("off", False, False)):
            team = Team(FakeDecide([]), emit=print, memory=mode)
            self.assertEqual((team.records_lessons(True), team.records_lessons(False)),
                             (after_success, after_failure), mode)

    def test_lean_reflection_skips_a_completed_run(self):
        decide = FakeDecide([step("decide", notes="x")])
        team = Team(decide, emit=lambda _: None, memory="lean")
        team("Architect role", "Design it.", stage="Architect")
        calls = len(decide.calls)
        team.reflect({"status": "done"}, completed=True)
        self.assertEqual(len(decide.calls), calls)

    def test_off_reads_no_memory(self):
        decide = FakeDecide([])
        team = Team(decide, emit=lambda _: None, memory="off")
        self.assertEqual(team("Architect role", "Design it.", stage="Architect"), "final")
        self.assertEqual([stage for stage, _, _ in decide.calls], ["Architect"])
        team.reflect({"status": "failed"})
        self.assertEqual(len(decide.calls), 1)

    def test_lean_loops_stop_after_four_steps(self):
        log = []
        decide = FakeDecide([step("list_files")] * 10)
        team = Team(decide, emit=log.append, memory="lean")
        team("Architect role", "Design it.", stage="Architect")
        memory_calls = [stage for stage, _, _ in decide.calls if stage.endswith(" memory")]
        self.assertEqual(len(memory_calls), 4)
        self.assertTrue(any("No decision after 4 tool steps" in line for line in log))
