"""Composed SDLC: one Project Manager entry point, three benign synthetic briefs.

The PM's answers are scripted, so these prove what the host validates, builds,
and runs for a plan, not how a live model would choose one."""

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

from examples.sdlc_fixtures import (BUG, FEATURE, MAPPING, MIGRATION, MIGRATION_CHECKER, SHIPPING,
                                    SHIPPING_CHECKER)
from team_agents.agent_retry import AgentRetry, RetryableAgentError
from team_agents.profiles import load_profiles
from team_agents.project_manager_agent import available_slots, validate
from team_agents.reviewer_agent import ask_agent_reviewer
from team_agents.sdlc_catalog import PATTERNS, SOURCES, VERSION
from tests.test_managed import DEFAULTS, PASS, REPORT
from tests.test_plan_release import DESIGN, PLAN, PROPOSAL
from tests.test_qa_agent import NOT_MAPPED, RUNNABLE_QA_PLAN
from workflows.managed import Checker, ManagedRelease, assemble, revising
from workflows.release import INDEPENDENT, JOBS
from workflows.runner import Step, run

ROLE = {key: profile.role for key, profile in load_profiles().items()}


def files(path, data):
    # Managed runs need Python source for QA Verify; the host checkers read only the JSON file.
    return {"files": [{"path": path, "content": json.dumps(data)},
                      {"path": "show.py", "content": f"print(open({path!r}).read())"}]}


GOOD_RULES = files(SHIPPING, {"fee_cents": 500, "free_from_cents": 5000})
WRONG_RULES = files(SHIPPING, {"fee_cents": 500, "free_from_cents": 4999})
GOOD_MAPPING = files(MAPPING, {"rename": {"fullname": "name"}, "dollars_to_cents": ["balance"]})
WRONG_MAPPING = files(MAPPING, {"rename": {"fullname": "full_name"}, "dollars_to_cents": ["balance"]})


def step(sid, kind, pattern, inputs, agent="", feeds=(), budget=0):
    return {"id": sid, "type": kind, "pattern": pattern, "agent": agent, "task": f"Do {sid}.",
            "inputs": list(inputs), "feeds": list(feeds), "budget": budget}


def plan(comparison, steps, **assignments):
    return {"catalog_version": VERSION,
            "comparison": [{"pattern": p, "decision": d, "reason": r} for p, d, r in comparison],
            "rationale": "Fits this brief.", "tradeoffs": "Costs extra steps; buys evidence.",
            "assignments": {**DEFAULTS, **assignments}, "steps": steps}


PLANS = {
    BUG: plan(
        [("test_first_fix", "use", "The brief names an exact failing total ($50.00) and the right fee."),
         ("discovery_prototype", "reject", "Intent is already precise: free shipping from $50.00."),
         ("canary_rollout", "defer", "Worth it for the real checkout; this lab never deploys.")],
        [step("reproduce", "check", "test_first_fix", ["baseline"]),
         step("retest", "check", "test_first_fix", ["proposal"], budget=2)]),
    FEATURE: plan(
        [("discovery_prototype", "use", "'Saved carts' has three readings; a sketch a person picks settles it."),
         ("thin_slices", "use", "Whatever is picked should ship as one small slice first."),
         ("test_first_fix", "defer", "No defect to reproduce, and this run has no checker.")],
        [step("interview", "advise", "discovery_prototype", ["goal"], agent="ceo"),
         step("sketch", "prototype", "discovery_prototype", ["goal", "interview"], agent="design_explorer"),
         step("pick", "gate", "discovery_prototype", ["sketch"], feeds=["plan"]),
         step("slice", "advise", "thin_slices", ["goal", "interview"], agent="spec_author",
              feeds=["plan", "design"])]),
    MIGRATION: plan(
        [("rehearsed_migration", "use", "Stored balances change shape; rollback must be rehearsed first."),
         ("independent_review", "use", "A second reader looks only for data loss in the mapping."),
         ("canary_rollout", "defer", "Needs production; this run can only rehearse on synthetic rows.")],
        [step("rollback_plan", "advise", "rehearsed_migration", ["approved_design"], agent="staff_engineer",
              feeds=["implement"]),
         step("rehearsal", "check", "rehearsed_migration", ["proposal"], budget=2),
         step("signoff", "gate", "rehearsed_migration", ["rehearsal"]),
         step("data_review", "review", "independent_review", ["proposal"], agent="release_engineer")]),
}


class Team:
    """Scripted answers keyed by output format. The PM answers by brief; the
    Implementer answers from a queue so a test controls each attempt."""

    def __init__(self, *proposals):
        self.proposals = list(proposals)
        self.calls, self.reviewed, self.plan_briefs = [], [], []

    def decide(self, role, task, *, stage, response_format=None, model=None, **_):
        self.calls.append((stage, task))
        name = response_format["json_schema"]["name"]
        if name == "managed_release_plan":
            return json.dumps(next(p for brief, p in PLANS.items() if json.dumps(brief) in task))
        if name == "implementation_files" and stage == "Implementer":
            return json.dumps(self.proposals.pop(0) if self.proposals else PROPOSAL)
        return json.dumps({"implementation_files": PROPOSAL, "specialist_report": REPORT,
                           "qa_verify_mapping": NOT_MAPPED}[name])

    def artifacts(self, *, stage, output_format, artifacts, **_):
        self.calls.append((stage, ""))
        name = output_format["json_schema"]["name"]
        if name == "review_verdict":
            self.reviewed.append((stage, deepcopy(artifacts["candidate"].value)))
        if name == "release_plan":
            self.plan_briefs.append(deepcopy(artifacts["brief"].value))
        return {"release_plan": json.dumps(PLAN), "technical_design": json.dumps(DESIGN),
                "qa_runtime_test_plan": json.dumps(RUNNABLE_QA_PLAN), "review_verdict": PASS}[name]

    def review(self):
        return partial(ask_agent_reviewer, decide=self.decide, artifact_runner=self.artifacts)

    def implementer_tasks(self):
        return [task for stage, task in self.calls if stage == "Implementer"]


def drive(brief, team, checker=None, on_output=None, composed_gates="y"):
    """The same entry point every run uses: plan, approve the team, then run what was approved."""
    managed = ManagedRelease(decide=team.decide, review=team.review(), artifact_runner=team.artifacts,
                             checker=checker)
    trace = []

    def prompt(text):
        trace.append("gate: " + text)
        return composed_gates if text.startswith("PM gate") else "y"

    controls = dict(retry=AgentRetry(prompt=lambda text: "s"), prompt=prompt, emit=lambda text: None,
                    on_start=trace.append)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        state = run(managed.planning(), {"goal": brief}, **controls)
        preview = managed.preview(state["team_plan"])
        nodes = managed.approved_nodes(state["approved_team"])
        try:
            state = run(nodes, state, **controls, **({"on_output": on_output(nodes)} if on_output else {}))
            stopped = None
        except SystemExit as exc:
            state, stopped = None, str(exc)
    return preview, trace, state, stopped


PM, TEAM = "Project Manager — team plan", "gate: Approve this team? [y/N] "
QA_PLAN_STEP, QA_VERIFY_STEP = "QA — QA Plan", "QA — QA Verify"
PLAN_GATE, DESIGN_GATE = "gate: Approve this plan? [y/N] ", "gate: Approve this design? [y/N] "


class SameEntryDifferentBriefsTests(TestCase):
    def test_three_briefs_compose_three_different_runs(self):
        bug, feature, migration = Team(WRONG_RULES, GOOD_RULES), Team(), Team(WRONG_MAPPING, GOOD_MAPPING)
        bug_run = drive(BUG, bug, SHIPPING_CHECKER)
        feature_run = drive(FEATURE, feature)
        migration_run = drive(MIGRATION, migration, MIGRATION_CHECKER)

        self.assertEqual(bug_run[1], [
            PM, TEAM, "shipping rules check on baseline", "Product Lead", PLAN_GATE, "Architect",
            DESIGN_GATE, QA_PLAN_STEP, "Implementer", QA_VERIFY_STEP, "shipping rules check retest",
            "Reviewer"])
        self.assertEqual(feature_run[1], [
            PM, TEAM, ROLE["ceo"], ROLE["design_explorer"],
            "gate: PM gate pick: accept sketch? [y/N] ", ROLE["spec_author"],
            "Product Lead", PLAN_GATE, "Architect", DESIGN_GATE, QA_PLAN_STEP, "Implementer",
            QA_VERIFY_STEP, "Reviewer"])
        self.assertEqual(migration_run[1], [
            PM, TEAM, "Product Lead", PLAN_GATE, "Architect", DESIGN_GATE, ROLE["staff_engineer"],
            QA_PLAN_STEP, "Implementer", QA_VERIFY_STEP, "migration rehearsal retest",
            "gate: PM gate signoff: accept rehearsal? [y/N] ",
            ROLE["release_engineer"], "Reviewer"])
        for team in (bug, feature, migration):
            self.assertEqual(team.calls[0][0], "Project Manager")  # the same planning entry

        # What was shown before approval is what ran, gates included.
        for preview, trace, _, stopped in (bug_run, feature_run, migration_run):
            self.assertIsNone(stopped)
            order = preview["execution_order"]
            self.assertEqual([row["name"] for row in order if row["kind"] != "gate"],
                             [name for name in trace if not name.startswith("gate: ")])
            self.assertEqual(sum(row["kind"] == "gate" for row in order),
                             sum(name.startswith("gate: ") for name in trace))
            self.assertEqual(preview["catalog_version"], VERSION)
        composed = {name: [row for row in run[0]["execution_order"] if row["reason"].startswith("composed")]
                    for name, run in (("bug", bug_run), ("feature", feature_run), ("migration", migration_run))}
        self.assertEqual({k: len(v) for k, v in composed.items()}, {"bug": 2, "feature": 4, "migration": 4})
        self.assertIn("Implement gets up to 2 attempt(s)", json.dumps(bug_run[0]["execution_order"]))
        self.assertIn("Sequential in this runtime", json.dumps(migration_run[0]["execution_order"]))

        # Feature: the person-accepted prototype and the slice advice reach the plan job.
        self.assertEqual(feature.plan_briefs[0]["specialist_advice"], (PROPOSAL, REPORT))
        # Migration: both reviewers, one after the other, saw the exact final mapping.
        self.assertEqual(migration.reviewed, [(ROLE["release_engineer"], GOOD_MAPPING),
                                              ("Reviewer", GOOD_MAPPING)])
        self.assertEqual(migration_run[2]["rehearsal"], {"verdict": "PASS", "checker": "migration rehearsal",
                                                         "failures": []})

    def test_a_failing_check_drives_one_real_revision_then_passes(self):
        team = Team(WRONG_RULES, GOOD_RULES)
        _, _, state, stopped = drive(BUG, team, SHIPPING_CHECKER)
        self.assertIsNone(stopped)
        self.assertEqual(state["reproduce"]["failures"], ["order of 5000 cents: fee 500, expected 0"])
        first, second = team.implementer_tasks()
        self.assertNotIn("check_feedback", first)
        self.assertIn("order of 4999 cents: fee 0, expected 500", second)  # the checker's real output
        self.assertEqual(state["proposal"], GOOD_RULES)
        self.assertEqual(state["retest"]["verdict"], "PASS")
        self.assertEqual(team.reviewed, [("Reviewer", GOOD_RULES)])

    def test_an_exhausted_budget_stops_before_review(self):
        team = Team(WRONG_RULES, WRONG_RULES, WRONG_RULES)
        _, trace, state, stopped = drive(BUG, team, SHIPPING_CHECKER)
        self.assertIn("still fails after 2 attempt(s)", stopped)
        self.assertIn("order of 4999 cents: fee 0, expected 500", stopped)
        self.assertEqual(len(team.implementer_tasks()), 2)
        self.assertEqual(trace[-1], "Implementer")
        self.assertEqual(team.reviewed, [])

    def test_a_retry_does_not_reset_the_attempt_budget(self):
        attempts = []

        def implement(_failure, *inputs):
            attempts.append(inputs)
            if len(attempts) == 1:
                raise RetryableAgentError("Implementer did not return clean JSON.")
            return WRONG_RULES

        loop = revising(implement, SHIPPING_CHECKER, 2)
        with self.assertRaises(RetryableAgentError):
            loop(None)
        with self.assertRaisesRegex(SystemExit, "after 2 attempt"):
            loop(None)
        with self.assertRaisesRegex(SystemExit, "after 2 attempt"):
            loop(None)  # re-entering again starts nothing new
        self.assertEqual(len(attempts), 2)

    def test_a_check_that_passes_on_the_baseline_stops_the_run(self):
        lenient = Checker("lenient", "always passes", lambda proposal: [],
                          baseline=SHIPPING_CHECKER.baseline)
        _, _, _, stopped = drive(BUG, Team(GOOD_RULES), lenient)
        self.assertIn("does not show the defect", stopped)


@skipUnless(importlib.util.find_spec("flask"), "optional Flask web UI dependency not installed")
class PublicationTests(TestCase):
    def webapp(self):
        from tests.test_webapp import _import_webapp
        return _import_webapp()

    def run_and_write(self, team, brief=BUG, checker=SHIPPING_CHECKER, path=SHIPPING, composed_gates="y"):
        webapp = self.webapp()
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)

            def writer(nodes):
                web = webapp.WebIO()
                web.seed_stages([n.name for n in nodes if isinstance(n, Step)])
                write = webapp.make_output_writer(run_dir, web, None, nodes)

                def on_output(name, result, rendered, ok):
                    web.start_stage(name)
                    write(name, result, rendered, ok)
                return on_output

            # These candidates are JSON data with no Python entrypoint; QA Verify has its own
            # tests (test_qa_verify), so here it passes and the other gates decide.
            passed = lambda *_a, **_k: {"verdict": "PASS", "checks": []}
            with patch("workflows.managed.verify", passed):
                self.stopped = drive(brief, team, checker, on_output=writer,
                                     composed_gates=composed_gates)[3]
            published = run_dir / "implementation" / path
            return published.read_text() if published.exists() else None, (run_dir / "draft").exists()

    def test_a_rejected_composed_gate_leaves_nothing_published(self):
        published, drafted = self.run_and_write(Team(GOOD_MAPPING), MIGRATION, MIGRATION_CHECKER, MAPPING,
                                                composed_gates="n")
        self.assertIn("Stopped at gate signoff", self.stopped)
        self.assertTrue(drafted)  # implement ran; its draft is not approved
        self.assertIsNone(published)

    def test_an_accepted_composed_gate_then_reviews_publish(self):
        published, _ = self.run_and_write(Team(GOOD_MAPPING), MIGRATION, MIGRATION_CHECKER, MAPPING)
        self.assertIsNone(self.stopped)
        self.assertEqual(published, GOOD_MAPPING["files"][0]["content"])

    def test_publishes_only_the_checked_and_reviewed_proposal(self):
        published, _ = self.run_and_write(Team(WRONG_RULES, GOOD_RULES))
        self.assertEqual(published, GOOD_RULES["files"][0]["content"])

    def test_an_exhausted_budget_publishes_nothing(self):
        published, drafted = self.run_and_write(Team(WRONG_RULES, WRONG_RULES))
        self.assertIsNone(published)
        self.assertFalse(drafted)

    def test_autonomous_approves_composed_gates_and_manual_still_asks(self):
        asked = []

        class Person:
            def check_stop(self):
                pass

            def emit(self, text):
                pass

            def prompt(self, text):
                asked.append(text)
                return "n"

        gate = "PM gate signoff: accept rehearsal? [y/N] "
        autonomous = self.webapp().make_approval_prompt(Person(), autonomous=True)
        self.assertEqual((autonomous("Approve this plan? [y/N] "), autonomous(gate)), ("y", "y"))
        self.assertEqual(asked, [])
        manual = self.webapp().make_approval_prompt(Person(), autonomous=False)
        self.assertEqual(manual(gate), "n")
        self.assertEqual(asked, [gate])


def checked(plan, checker=None):
    roster = load_profiles()
    return validate(json.dumps(plan), slots=available_slots(roster), jobs=JOBS, roster=roster,
                    independent=INDEPENDENT, checker=checker)


def edited(brief, change):
    bad = deepcopy(PLANS[brief])
    change(bad)
    return bad


class HostValidationTests(TestCase):
    def test_the_scripted_plans_are_valid(self):
        self.assertTrue(checked(PLANS[BUG], SHIPPING_CHECKER))
        self.assertTrue(checked(PLANS[FEATURE]))
        self.assertTrue(checked(PLANS[MIGRATION], MIGRATION_CHECKER))

    def test_invalid_plans_fail_closed(self):
        steps = lambda plan: plan["steps"]
        cases = [
            (PLANS[BUG], None, "no checker"),  # a check needs a host checker in this run
            (edited(FEATURE, lambda p: steps(p)[0].update(type="deploy")), None, "type must be one of"),
            (edited(FEATURE, lambda p: p["comparison"][2].update(pattern="canary_rollout", decision="use")),
             None, "knowledge only"),
            (edited(FEATURE, lambda p: p["comparison"][1].update(reason=PATTERNS["thin_slices"]["fit"])),
             None, "not repeat the catalog"),
            (edited(FEATURE, lambda p: steps(p)[1].update(inputs=["goal", "slice"])), None, "inputs must name"),
            (edited(FEATURE, lambda p: steps(p)[2].update(inputs=["proposal"], feeds=[])), None,
             "prototype sketch needs a gate"),
            (edited(FEATURE, lambda p: steps(p)[3].update(inputs=["goal", "sketch"])), None,
             "only a gate may take a prototype"),
            (edited(FEATURE, lambda p: steps(p)[2].update(inputs=["proposal"], feeds=["implement"])), None,
             "cannot feed implement"),
            (edited(FEATURE, lambda p: steps(p)[3].update(inputs=["approved_design"])), None,
             "cannot feed plan"),
            # A prototype's evidence must reach plan through a person's gate.
            (edited(FEATURE, lambda p: steps(p)[2].update(feeds=[])), None,
             "prototype sketch needs a gate that reads it and feeds plan"),
            (edited(FEATURE, lambda p: steps(p)[1].update(inputs=["approved_plan"])), None,
             "a prototype must come before plan"),
            # A gate after review would come after publication.
            (edited(MIGRATION, lambda p: steps(p)[2].update(inputs=["review"])), MIGRATION_CHECKER,
             "a gate cannot read review"),
            (edited(FEATURE, lambda p: steps(p)[0].update(agent="sre")), None, "works only in the readiness"),
            (edited(FEATURE, lambda p: steps(p)[0].update(agent="implementer")), None, "repeats an agent"),
            (edited(FEATURE, lambda p: steps(p)[2].update(agent="ceo")), None, "agent must be empty"),
            (edited(FEATURE, lambda p: steps(p)[0].update(id="proposal")), None, "must be a new"),
            (edited(FEATURE, lambda p: steps(p).extend(
                step(f"extra_{i}", "advise", "thin_slices", ["goal"], agent=a, feeds=["plan"])
                for i, a in enumerate(("office_hours", "eng_manager", "devex_lead", "senior_designer",
                                       "design_partner")))), None, "at most 8"),
            (edited(BUG, lambda p: steps(p)[1].update(budget=4)), SHIPPING_CHECKER, "budget must be 1 to 3"),
            (edited(BUG, lambda p: steps(p).pop(0)), SHIPPING_CHECKER, "evidence is missing"),
            (edited(MIGRATION, lambda p: steps(p).pop(2)), MIGRATION_CHECKER, "evidence is missing"),
            (edited(MIGRATION, lambda p: steps(p)[3].update(agent="implementer")), MIGRATION_CHECKER,
             "repeats an agent"),
            (edited(MIGRATION, lambda p: p.update(catalog_version="0")), MIGRATION_CHECKER, "catalog_version"),
            (edited(BUG, lambda p: p.update(policies=["skip_review"])), SHIPPING_CHECKER, "expected exactly"),
        ]
        for bad, checker, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(RetryableAgentError, reason):
                checked(bad, checker)

    def test_the_approved_plan_is_checked_again_before_it_runs(self):
        with self.assertRaisesRegex(RetryableAgentError, "no checker"):
            assemble(PLANS[BUG], decide=None, review=None)

    def test_the_catalog_is_versioned_cited_and_honest_about_support(self):
        self.assertTrue(VERSION)
        for name, card in PATTERNS.items():
            self.assertTrue({"summary", "fit", "poor_fit", "tradeoffs", "evidence", "sources", "support",
                             "steps"} <= set(card), name)
            self.assertIn(card["support"], ("executable", "partial", "knowledge_only"))
            self.assertTrue(card["sources"] and set(card["sources"]) <= set(SOURCES), name)
            if card["support"] != "executable" or name in ("test_first_fix", "discovery_prototype",
                                                           "independent_review"):
                self.assertTrue(card.get("limits"), name)
        self.assertEqual(PATTERNS["canary_rollout"]["steps"], ())
