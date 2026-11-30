import contextlib
import importlib.util
import io
import json
from copy import deepcopy
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from team_agents.agent_retry import AgentRetry, RetryableAgentError
from team_agents.architect_agent import technical_design
from team_agents.implementer_agent import implement
from team_agents.profiles import load_profiles, read_profile
from team_agents.project_manager_agent import available_slots, response_format, validate
from team_agents.product_lead_agent import product_plan
from team_agents.reviewer_agent import ask_agent_reviewer
from team_agents.sdlc_catalog import VERSION
from team_agents.workbench import agent_stages
from tests.test_plan_release import DESIGN, PLAN, PROPOSAL
from tests.test_qa_agent import NOT_MAPPED, QA_PLAN, RUNNABLE_QA_PLAN
from workflows.managed import QA_VERIFY_NOTE, ManagedRelease, assemble, describe, security_review
from workflows.release import INDEPENDENT, JOBS, release_workflow
from workflows.runner import Step, run

CHOSEN = ("cso", "debugger", "performance_engineer", "staff_engineer")
DEFAULTS = {"plan": "product_lead", "design": "architect", "qa_plan": "qa",
            "implement": "implementer", "review": "reviewer"}
REPORT = {"summary": "Advice.", "findings": [], "recommendations": [], "unknowns": []}
PASS = '{"verdict":"PASS","blockers":[]}'


COMPARE = [{"pattern": "direct_delivery", "decision": "use", "reason": "The brief is small and clear."},
           {"pattern": "canary_rollout", "decision": "reject", "reason": "Nothing here is deployed."}]
# What each PR #13 phase read and fed, as composed advise steps.
PHASES = {"discovery": (["goal"], ["plan", "design"]),
          "assurance": (["approved_plan", "approved_design", "qa_plan"], ["implement"]),
          "readiness": (["approved_plan", "qa_plan", "proposal", "review"], [])}


def team(assignments=None, steps=()):
    return {"catalog_version": VERSION, "comparison": COMPARE, "rationale": "Needed.",
            "tradeoffs": "Few handoffs; problems surface only at review.",
            "assignments": {**DEFAULTS, **(assignments or {})}, "steps": list(steps)}


def members(phase, *keys):
    inputs, feeds = PHASES[phase]
    return [{"id": f"{phase}_{i}", "type": "advise", "pattern": "direct_delivery", "agent": key,
             "task": f"Advise as {key}.", "inputs": inputs, "feeds": feeds, "budget": 0}
            for i, key in enumerate(keys, start=1)]


def checked(plan, roster=None):
    roster = load_profiles() if roster is None else roster
    return validate(json.dumps(plan), slots=available_slots(roster), jobs=JOBS, roster=roster,
                    independent=INDEPENDENT)


def roster_with(root, name, text):
    path = Path(root) / f"{name}.md"
    path.write_text(text, encoding="utf-8")
    return {**load_profiles(), name: read_profile(path)}


AUDITOR = """# Independent Auditor

## Goal

Check a proposal against the approved requirements.

## Persona

A meticulous auditor who reads every line before signing off.

## Instructions

Report only blocking defects, each with evidence.
"""

SECURITY_LEAD = """# Security Lead

## Goal

Review designs and code for defensive security risks.

## Policy

- defensive_security_review

## Instructions

Describe defensive control gaps and mitigations only.
"""


class FakeTeam:
    """Answers every job by its output format and records who was asked."""

    def __init__(self, pm_plan=None):
        self.pm_plan = pm_plan
        self.calls = []

    def decide(self, role, task, *, stage, response_format=None, model=None, **_):
        self.calls.append((stage, role, model))
        name = response_format["json_schema"]["name"]
        return {"managed_release_plan": json.dumps(self.pm_plan),
                "implementation_files": json.dumps(PROPOSAL),
                "qa_verify_mapping": json.dumps(NOT_MAPPED),
                "specialist_report": json.dumps(REPORT)}[name]

    def artifacts(self, *, role, stage, output_format, model, **_):
        self.calls.append((stage, role, model))
        return {"release_plan": json.dumps(PLAN), "technical_design": json.dumps(DESIGN),
                "qa_test_plan": json.dumps(QA_PLAN), "qa_runtime_test_plan": json.dumps(RUNNABLE_QA_PLAN),
                "review_verdict": PASS}[output_format["json_schema"]["name"]]

    def review(self):
        return partial(ask_agent_reviewer, decide=self.decide, artifact_runner=self.artifacts)


def quiet_run(nodes, state, prompt=lambda text: "y"):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return run(nodes, state, retry=AgentRetry(), prompt=prompt, emit=lambda text: None)


class ManagedTeamTests(TestCase):
    def test_project_manager_sees_the_whole_roster_and_may_pick_any_number(self):
        roster = load_profiles()
        slots = available_slots(roster)
        self.assertEqual({key for phase in slots.values() for key in phase}, set(roster))
        plan = team(steps=members("assurance", *CHOSEN))
        self.assertEqual(checked(plan), plan)
        schema = response_format(slots, JOBS, roster)["json_schema"]["schema"]["properties"]
        step = schema["steps"]["items"]["properties"]
        self.assertEqual(step["agent"]["enum"], ["", *sorted(roster)])
        self.assertNotIn("check", step["type"]["enum"])  # no checker in this run
        self.assertNotIn("canary_rollout", step["pattern"]["enum"])  # knowledge only
        self.assertEqual(schema["assignments"]["required"], list(JOBS))
        self.assertEqual(schema["assignments"]["properties"]["review"]["enum"], sorted(roster))

    def test_every_profiled_agent_gets_memory_and_tools(self):
        stages = agent_stages()
        self.assertTrue({"Project Manager", "Operations"} <= stages)
        self.assertEqual({p.role for p in load_profiles().values()}, stages)

    def test_specialists_sit_around_the_jobs(self):
        plan = team(steps=[*members("discovery", "ceo"), *members("assurance", "cso", "debugger"),
                           *members("readiness", "sre")])
        nodes = assemble(plan, decide=None, review=None)
        profiles = load_profiles()
        names = [node.name for node in nodes if isinstance(node, Step)]
        self.assertEqual(names, [profiles["ceo"].role, "Product Lead", "Architect", "QA — QA Plan",
                                 profiles["cso"].role, profiles["debugger"].role,
                                 "Implementer", "QA — QA Verify", "Reviewer", "Security Review",
                                 profiles["sre"].role])
        architect = next(node for node in nodes if getattr(node, "job", None) == "design")
        self.assertIn("discovery_1", architect.inputs)

    def test_chosen_team_runs_and_advice_reaches_the_jobs(self):
        fake = FakeTeam(team(steps=members("discovery", "ceo")))
        managed = ManagedRelease(decide=fake.decide, review=None)
        state = quiet_run(managed.planning(), {"goal": "g"})
        self.assertEqual(fake.calls[0][0], "Project Manager")
        nodes = managed.approved_nodes(state["approved_team"])
        state = quiet_run(nodes[:1], state, prompt=None)
        self.assertEqual(state["discovery_1"], REPORT)
        seen = {}

        def runner(*, artifacts, **kwargs):
            seen["brief"] = artifacts["brief"].value
            return json.dumps({"release_goal": "g", "in_scope": [], "out_of_scope": [],
                               "acceptance_criteria": ["a"], "open_questions": []})

        def architect(*, artifacts, required, **kwargs):
            seen["architect"] = (artifacts["specialist_advice"].value, required)
            return json.dumps(DESIGN)

        technical_design(None, "g", {}, state["discovery_1"], decide=None, artifact_runner=architect)
        self.assertEqual(seen["architect"], ((REPORT,), {"approved_plan", "specialist_advice"}))
        product_plan(None, "g", state["discovery_1"], decide=None, artifact_runner=runner)
        self.assertEqual(seen["brief"]["specialist_advice"], (REPORT,))
        decide_files = lambda role, task, **kw: seen.update(impl=task) or json.dumps(PROPOSAL)
        implement(None, "g", {}, {}, QA_PLAN, REPORT, decide=decide_files)
        self.assertIn('"specialist_advice"', seen["impl"])
        self.assertIn('"qa_plan"', seen["impl"])

    def test_a_security_blocker_ends_the_run_without_a_retry(self):
        calls = []

        def runner(**kwargs):
            calls.append(kwargs["stage"])
            return json.dumps({"verdict": "CHANGES_REQUIRED", "blockers": [
                {"file": "a.py", "evidence": "eval(x)", "consequence": "Runs input."}]})

        with self.assertRaisesRegex(SystemExit, "Runs input"):
            AgentRetry(prompt=lambda text: "r").run(
                "Security Review",
                lambda _: security_review(None, {}, {}, {}, decide=None,
                                          profile=load_profiles()["cso"], artifact_runner=runner))
        self.assertEqual(calls, ["Chief Security Officer"])

    def test_no_security_review_unless_a_policy_agent_is_chosen(self):
        nodes = assemble(team(steps=members("assurance", "debugger")), decide=None, review=None)
        self.assertNotIn("security_review", [getattr(node, "job", None) for node in nodes])


class DynamicIdentityTests(TestCase):
    def test_a_new_markdown_profile_does_a_required_job_with_its_own_persona(self):
        with TemporaryDirectory() as root:
            roster = roster_with(root, "auditor", AUDITOR)
        fake = FakeTeam(team({"review": "auditor"}, members("assurance", "cso")))
        managed = ManagedRelease(decide=fake.decide, review=fake.review(),
                                 artifact_runner=fake.artifacts, roster=roster)
        shown = []

        def approve(text):
            shown.append(deepcopy(managed.preview(managed.proposed[0])["execution_order"]))
            return "y"

        planning = managed.planning()
        state = quiet_run(planning, {"goal": "g"}, prompt=approve)
        expected = [
            {"step": 1, "kind": "agent", "reason": "bootstrapped controller",
             "name": "Project Manager — team plan", "job": "team_plan", "agent": "project_manager"},
            {"step": 2, "kind": "gate", "reason": "approval gate", "name": "Human approval of the team_plan"},
            {"step": 3, "kind": "agent", "reason": "staff assignment", "name": "Product Lead",
             "job": "plan", "agent": "product_lead"},
            {"step": 4, "kind": "gate", "reason": "approval gate", "name": "Human approval of the plan"},
            {"step": 5, "kind": "agent", "reason": "staff assignment", "name": "Architect",
             "job": "design", "agent": "architect"},
            {"step": 6, "kind": "gate", "reason": "approval gate", "name": "Human approval of the design"},
            {"step": 7, "kind": "agent", "reason": "staff assignment", "name": "QA — QA Plan",
             "job": "qa_plan", "agent": "qa"},
            {"step": 8, "kind": "agent", "reason": "composed step", "name": "Chief Security Officer",
             "job": "assurance_1", "agent": "cso", "note": "direct_delivery: Advise as cso."},
            {"step": 9, "kind": "agent", "reason": "staff assignment", "name": "Implementer",
             "job": "implement", "agent": "implementer"},
            {"step": 10, "kind": "check", "reason": "staff assignment (QA Plan seat)",
             "name": "QA — QA Verify", "job": "qa_verify", "agent": "qa", "note": QA_VERIFY_NOTE},
            {"step": 11, "kind": "check", "reason": "staff assignment", "name": "Independent Auditor",
             "job": "review", "agent": "auditor"},
            {"step": 12, "kind": "check", "reason": "policy check", "name": "Security Review",
             "job": "security_review", "agent": "cso"},
        ]
        self.assertEqual(shown, [expected])  # shown at the team approval, before any delivery
        self.assertNotIn("execution_order", state["team_plan"])  # the raw PM plan is what's kept
        self.assertEqual(state["approved_team"]["assignments"]["review"], "auditor")
        self.assertEqual(state["approved_team"]["steps"], members("assurance", "cso"))
        nodes = managed.approved_nodes(state["approved_team"])
        self.assertIs(nodes, managed.proposed[1])
        self.assertEqual(describe((*managed.planning(), *nodes)), expected)
        self.assertIs(managed.planning()[1], planning[1])
        self.assertEqual(json.loads(planning[0].render(state["team_plan"]))["execution_order"], expected)

        with patch.dict("os.environ", {"LAB_AUDITOR_MODEL": "audit-model"}, clear=True):
            quiet_run(nodes, state)
        stages = [call[0] for call in fake.calls]
        self.assertEqual(stages[1:], ["Product Lead", "Architect", "QA", "Chief Security Officer",
                                      "Implementer", "QA — QA Verify", "Independent Auditor",
                                      "Chief Security Officer"])
        _, role, model = fake.calls[-2]
        self.assertIn("meticulous auditor", role)
        self.assertIn("the contract wins", role)
        self.assertNotIn("conservative code reviewer", role)
        self.assertEqual(model, "audit-model")

    def test_legacy_job_model_settings_still_apply_to_defaults(self):
        fake = FakeTeam()
        nodes = release_workflow(decide=fake.decide, review=fake.review(), artifact_runner=fake.artifacts)
        with patch.dict("os.environ", {"LAB_REVIEW_MODEL": "r", "LAB_PRODUCT_MODEL": "p",
                                       "DEFAULT_MODEL": "d"}, clear=True):
            quiet_run(nodes, {"goal": "g"})
        self.assertEqual({stage: model for stage, _, model in fake.calls},
                         {"Product Lead": "p", "Architect": "d", "QA": "d", "Implementer": "d",
                          "Reviewer": "r"})

    def test_invalid_mappings_are_refused(self):
        missing = team()
        del missing["assignments"]["qa_plan"]
        for plan, reason in (
                (team({"review": "nobody"}), "assignments.review needs an agent ID"),
                (missing, "exactly these jobs"),
                ({**team(), "assignments": {**DEFAULTS, "team_plan": "ceo"}}, "exactly these jobs"),
                (team({"design": "product_lead"}), "repeats an agent"),
                (team(steps=members("discovery", "architect")), "repeats an agent"),
                ({**team(), "security_review": False}, "expected exactly"),
        ):
            with self.assertRaisesRegex(RetryableAgentError, reason):
                checked(plan)
            if "security_review" not in plan:  # the approved plan is checked again before it runs
                with self.assertRaisesRegex(RetryableAgentError, reason):
                    assemble(plan, decide=None, review=None)

    def test_no_agent_reviews_its_own_implementation(self):
        with self.assertRaisesRegex(RetryableAgentError, "review cannot be the implement agent"):
            checked(team({"review": "implementer"}))
        with self.assertRaisesRegex(RetryableAgentError, "review cannot be the implement agent"):
            checked(team({"implement": "ceo", "review": "ceo"}))

    def test_controller_profiles_may_hold_delivery_seats(self):
        plan = checked(team({"review": "project_manager", "qa_plan": "operations"}))
        nodes = assemble(plan, decide=None, review=None)
        jobs = {node.job: node.name for node in nodes if isinstance(node, Step)}
        self.assertEqual((jobs["review"], jobs["qa_plan"], jobs["qa_verify"]),
                         ("Project Manager", "Operations — QA Plan", "Operations — QA Verify"))
        planning = ManagedRelease(decide=None, review=None).planning()
        self.assertNotIn(planning[0].name, jobs.values())

    def test_security_policy_comes_from_markdown_not_an_agent_id(self):
        with TemporaryDirectory() as root:
            roster = roster_with(root, "security_lead", SECURITY_LEAD)
            roster.pop("cso")
            (Path(root) / "bad.md").write_text("# Bad\n\n## Policy\n\n- skip_reviews\n\nX\n")
            with self.assertRaisesRegex(ValueError, "Unknown Policy"):
                read_profile(Path(root) / "bad.md")
        for plan in (team(steps=members("readiness", "security_lead")), team({"design": "security_lead"})):
            nodes = assemble(checked(plan, roster), decide=None, review=None, roster=roster)
            security = [node for node in nodes if getattr(node, "job", None) == "security_review"]
            self.assertEqual([(node.agent, node.kind) for node in security], [("security_lead", "check")])
            self.assertEqual(nodes[-1 if not plan["steps"] else -2], security[0])

    def test_a_policy_agent_may_implement_and_the_reviewer_checks_it(self):
        plan = checked(team({"implement": "cso"}))
        nodes = assemble(plan, decide=None, review=None)
        security = [n for n in nodes if getattr(n, "job", None) == "security_review"]
        self.assertEqual([(n.agent, n.kind) for n in security], [("reviewer", "check")])
        self.assertEqual(nodes[-1], security[0])
        with self.assertRaisesRegex(RetryableAgentError, "review cannot be the implement agent"):
            checked(team({"implement": "cso", "review": "cso"}))

    def test_a_marked_non_author_is_still_preferred(self):
        with TemporaryDirectory() as root:
            roster = roster_with(root, "security_lead", SECURITY_LEAD)
        plan = checked(team({"implement": "cso"}, members("readiness", "security_lead")), roster)
        nodes = assemble(plan, decide=None, review=None, roster=roster)
        self.assertEqual([n.agent for n in nodes if getattr(n, "job", None) == "security_review"],
                         ["security_lead"])

    def test_declined_or_altered_team_runs_no_delivery_work(self):
        fake = FakeTeam(team())
        managed = ManagedRelease(decide=fake.decide, review=None)
        with self.assertRaisesRegex(SystemExit, "No delivery work"):
            managed.approved_nodes(team())
        with self.assertRaisesRegex(SystemExit, "No delivery work"):
            quiet_run(managed.planning(), {"goal": "g"}, prompt=lambda text: "n")
        state = quiet_run(managed.planning(), {"goal": "g"})
        altered = deepcopy(state["approved_team"])
        altered["assignments"]["review"] = "ceo"
        with self.assertRaisesRegex(SystemExit, "not the one proposed"):
            managed.approved_nodes(altered)
        self.assertEqual([call[0] for call in fake.calls], ["Project Manager", "Project Manager"])


class RuntimeParityTests(TestCase):
    def delivery(self):
        with TemporaryDirectory() as root:
            roster = roster_with(root, "auditor", AUDITOR)
        fake = FakeTeam()
        plan = checked(team({"review": "auditor"},
                            [*members("assurance", "cso"), *members("readiness", "sre")]), roster)
        nodes = assemble(plan, decide=fake.decide, review=fake.review(),
                         artifact_runner=fake.artifacts, roster=roster)
        return fake, nodes

    def test_native_runtime_runs_the_assigned_identities(self):
        fake, nodes = self.delivery()
        state = quiet_run(nodes, {"goal": "g"})
        self.assertEqual(state["security_review"]["verdict"], "PASS")
        self.assertIn("Independent Auditor", [call[0] for call in fake.calls])

    @skipUnless(importlib.util.find_spec("crewai"), "optional CrewAI not installed")
    def test_crewai_flow_runs_the_same_identities_in_the_same_order(self):
        from runtimes.crewai_runtime import run_flow
        native, nodes = self.delivery()
        quiet_run(nodes, {"goal": "g"})
        crew, nodes = self.delivery()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            run_flow(nodes, {"goal": "g"}, retry=AgentRetry(), prompt=lambda text: "y",
                     emit=lambda text: None)
        self.assertEqual([c[0] for c in crew.calls], [c[0] for c in native.calls])
