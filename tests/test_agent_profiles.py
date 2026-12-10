import contextlib
from dataclasses import replace
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import plan_release
from team_agents.agent_retry import AgentRetry, RetryableAgentError
from team_agents.profiles import default_agent, instructions_for, load_profiles
from team_agents.project_manager_agent import available_slots
from team_agents.advisory import MAX_ARTIFACT_BYTES, main, read_artifact, run_specialist
from workflows.release import default_team


class AgentProfilesTests(TestCase):
    def test_all_profiles_have_matching_role_instructions(self):
        profiles = load_profiles()
        self.assertEqual(set(profiles), set("""
            product_lead architect qa implementer reviewer project_manager operations
            ceo cso debugger deploy_engineer design_engineer design_explorer design_partner
            designer_who_codes devex_lead documentation_author dx_tester eng_manager office_hours
            performance_engineer qa_lead qa_reporter release_engineer retro_facilitator senior_designer
            spec_author sre staff_engineer support_agent technical_writer decision_adviser
        """.split()))
        for key, profile in profiles.items():
            text = instructions_for(key)
            self.assertIn(profile.persona, text)
            self.assertIn("responsibilities, not permissions", text)
            for capability in profile.capabilities:
                self.assertIn(capability, text)

    def test_defaults_and_policies_come_from_markdown(self):
        profiles = load_profiles()
        self.assertEqual({job: default_agent(job, profiles) for job in (
            "plan", "design", "qa_plan", "implement", "review", "team_plan", "operations")}, {
            "plan": "product_lead", "design": "architect", "qa_plan": "qa",
            "implement": "implementer", "review": "reviewer", "team_plan": "project_manager",
            "operations": "operations"})
        self.assertEqual({key for key, p in profiles.items() if p.policies}, {"cso"})
        with TemporaryDirectory() as root:
            for name in ("one", "two"):
                (Path(root) / f"{name}.md").write_text(
                    f"# {name.title()}\n\nPlan.\n\n## Default For\n\n- plan\n", encoding="utf-8")
            with patch("team_agents.profiles.ROLES_DIR", Path(root)):
                for job in ("plan", "design"):
                    with self.assertRaisesRegex(ValueError, f"'- {job}' under ## Default For"):
                        default_agent(job)

    def test_default_team_gives_each_agent_one_release_seat(self):
        team = default_team()
        self.assertEqual({job: p.key for job, p in team.items()}, {
            "plan": "product_lead", "design": "architect", "qa_plan": "qa",
            "implement": "implementer", "review": "reviewer"})
        roster = load_profiles()
        roster["architect"] = replace(roster["architect"], defaults=("design", "qa_plan"))
        roster["qa"] = replace(roster["qa"], defaults=())
        message = r"architect\.md lists both '- design' and '- qa_plan'"
        with self.assertRaisesRegex(ValueError, message):
            default_team(roster)
        decide = Mock()
        with (patch.object(sys, "argv", ["plan_release", "Build it."]),
              patch("workflows.release.load_profiles", return_value=roster),
              patch.object(plan_release, "ask_role", decide),
              self.assertRaisesRegex(SystemExit, "Configuration error: " + message)):
            plan_release.main()
        decide.assert_not_called()

    def test_new_agent_only_needs_one_markdown_file(self):
        report = {"summary": "One observation.", "findings": [], "recommendations": [], "unknowns": []}
        with TemporaryDirectory() as root:
            roles = Path(root)
            (roles / "release_notes.md").write_text(
                "# Release Notes\n\nDraft a concise changelog.\n", encoding="utf-8",
            )
            with patch("team_agents.profiles.ROLES_DIR", roles):
                self.assertEqual(set(load_profiles()), {"release_notes"})
                self.assertIn("release_notes", available_slots()["readiness"])
                decide = Mock(return_value=json.dumps(report))
                self.assertEqual(run_specialist("release_notes", "Draft notes", [],
                                               decide=decide, retry=AgentRetry()), report)
                self.assertIn("Draft a concise changelog.", decide.call_args.args[0])

    def test_specialist_cli_passes_only_explicit_evidence_and_uses_selected_route(self):
        verdict = {"summary": "Improve the quickstart.", "findings": [], "recommendations": [], "unknowns": []}
        with TemporaryDirectory() as root:
            artifact = Path(root) / "guide.txt"
            artifact.write_text("Existing guide", encoding="utf-8")
            (Path(root) / "unrelated.txt").write_text("Never send this", encoding="utf-8")
            argv = ["team_agents", "--artifact", str(artifact), "technical_writer", "Review the guide."]
            with (patch.object(sys, "argv", argv),
                  patch.dict("os.environ", {"LAB_TECHNICAL_WRITER_MODEL": "test-model"}, clear=True),
                  patch.object(plan_release, "ask_role", return_value=json.dumps(verdict)) as decide,
                  contextlib.redirect_stdout(io.StringIO()) as output):
                main()
        role, task = decide.call_args.args
        self.assertIn("Technical Writer", role)
        self.assertEqual(json.loads(task.rsplit("\n\n", 1)[1])["evidence"], [
            {"name": "guide.txt", "contents": "Existing guide"}
        ])
        self.assertNotIn(str(artifact.parent), task)
        self.assertEqual(decide.call_args.kwargs["model"], "test-model")
        self.assertEqual(json.loads(output.getvalue()), verdict)

    def test_specialist_report_cannot_request_actions(self):
        decide = Mock(return_value='{"summary":"Ready","findings":[],"recommendations":[],"unknowns":[],"deploy":true}')
        with (patch("builtins.input", return_value="r"), contextlib.redirect_stderr(io.StringIO()),
              self.assertRaisesRegex(RetryableAgentError, "report format")):
            run_specialist("deploy_engineer", "Assess readiness.", [], decide=decide, retry=AgentRetry())
        self.assertEqual(decide.call_count, 2)

    def test_artifact_size_and_symlink_bounds(self):
        with TemporaryDirectory() as root:
            artifact = Path(root) / "large.txt"
            artifact.write_bytes(b"a" * (MAX_ARTIFACT_BYTES + 1))
            with self.assertRaisesRegex(ValueError, "32 KiB"):
                read_artifact(artifact)
            link = Path(root) / "link.txt"
            link.symlink_to(artifact)
            with self.assertRaises(OSError):
                read_artifact(link)
