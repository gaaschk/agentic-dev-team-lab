"""Release workflow: the jobs, their order, named handoffs, and approval rules.

The host owns each job's contract (inputs, output schema, tools, approvals).
Which roster agent does a job is configuration: a Project Manager assignment,
or the agent whose Markdown lists the job under ## Default For."""

import json
from functools import partial

from team_agents.architect_agent import technical_design
from team_agents.implementer_agent import implement
from team_agents.product_lead_agent import product_plan
from team_agents.profiles import default_agent, load_profiles
from team_agents.qa_agent import request_plan as request_qa
from team_agents.reviewer_agent import reviewed_preview
from team_agents.role_agents import run as run_agent

from .runner import Approval, Step

# Every release job, in order, with the contract a Project Manager staffs it for.
JOBS = {
    "plan": "Propose the smallest useful release plan with observable acceptance criteria; a human approves it.",
    "design": "Turn the approved plan into a concrete technical design; a human approves it.",
    "qa_plan": "Plan black-box acceptance checks from the approved criteria before any code exists; "
               "in web runs, the same agent then maps them to checks the host runs on the candidate (QA Verify).",
    "implement": "Propose file paths and contents for the approved plan and design.",
    "review": "Review the exact proposal for blocking defects; the verdict gates publication.",
}
# A job's agent may not also hold the job it checks: no one reviews their own work.
INDEPENDENT = {"review": "implement"}


def pretty(data):
    return json.dumps(data, indent=2)


def default_team(roster=None):
    roster = load_profiles() if roster is None else roster
    team, seats = {}, {}
    for job in JOBS:
        key = default_agent(job, roster)
        # Each step is named for its agent, so one agent may hold only one delivery seat.
        if key in seats:
            raise ValueError(f"{key}.md lists both '- {seats[key]}' and '- {job}' under ## Default For; "
                             "each release job needs a different default agent.")
        seats[key], team[job] = job, roster[key]
    return team


def release_workflow(*, decide, review, artifact_runner=run_agent, team=None, runtime=None):
    """team maps each job to a Profile; without one, the Markdown defaults run it.
    runtime (managed runs) makes QA Plan classify its checks for that host and block
    before implementation on any it cannot run; the CLI preview passes none."""
    team = default_team() if team is None else team
    planner, designer, tester, implementer, reviewer = (team[job] for job in JOBS)

    def qa(failure, plan, design):
        return request_qa(plan, design, decide=decide, failure=failure,
                          artifact_runner=artifact_runner, profile=tester, runtime=runtime)

    def review_preview(_failure, plan, design, proposal):
        return reviewed_preview(review, plan, design, proposal, profile=reviewer)

    return (
        Step(planner.role, ("goal",), "plan",
             partial(product_plan, decide=decide, artifact_runner=artifact_runner, profile=planner),
             before=f"\nAsking the {planner.role} for a release plan…\n", render=pretty,
             auto_retryable=True, job="plan", agent=planner.key),
        Approval("plan", "approved_plan", "Approve this plan? [y/N] ",
                 f"Stopped. {designer.role} not called."),
        Step(designer.role, ("goal", "approved_plan"), "design",
             partial(technical_design, decide=decide, artifact_runner=artifact_runner, profile=designer),
             before=f"\nHanding the approved plan to the {designer.role}…\n",
             render=lambda result: "\n" + pretty(result),
             retry_stop=f"Stopped. {implementer.role} not called.", auto_retryable=True,
             job="design", agent=designer.key),
        Approval("design", "approved_design", "Approve this design? [y/N] ",
                 f"Stopped. {implementer.role} not called."),
        Step(f"{tester.role} — QA Plan", ("approved_plan", "approved_design"), "qa_plan", qa,
             before="\nPlanning independent QA checks before implementation…\n",
             render=lambda result: pretty(result) + "\nQA plan only. No tests have run.",
             auto_retryable=True, job="qa_plan", agent=tester.key),
        Step(implementer.role, ("goal", "approved_plan", "approved_design", "qa_plan"), "proposal",
             partial(implement, decide=decide, profile=implementer),
             before=f"\nAsking the {implementer.role} to propose file paths and contents…\n",
             render=pretty, auto_retryable=True, job="implement", agent=implementer.key),
        Step(reviewer.role, ("approved_plan", "approved_design", "proposal"), "review",
             review_preview, before="\nReviewing the implementation preview…\n", render=pretty,
             auto_retryable=True, job="review", agent=reviewer.key, kind="check"),
    )
