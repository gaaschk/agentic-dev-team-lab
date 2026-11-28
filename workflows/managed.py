"""The Project Manager staffs the host's jobs; the host decides where they sit."""

from copy import deepcopy
from dataclasses import replace
from functools import partial

from team_agents.advisory import request_report
from team_agents.markdown import to_markdown
from team_agents.model_config import agent_model
from team_agents.profiles import default_agent, load_profiles
from team_agents.project_manager_agent import available_slots, check, policy_reviewer, project_plan
from team_agents.reviewer_agent import REVIEW_FORMAT, parse_review, review_artifacts
from team_agents.role_agents import run as run_agent

from .release import INDEPENDENT, JOBS, pretty, release_workflow
from .runner import Approval, Step


SECURITY_REVIEW = "Security Review"
_SECURITY_TASK = (
    "Now review the exact proposal for security defects only; do not edit or execute it. "
    "Block only on defects that someone could exploit, or that expose or destroy data, in "
    "the approved use. Hardening ideas, style, and missing features are never blockers. "
    "For each blocker give the file, the relevant expression, and the consequence. "
    "Return PASS with no blockers if there is none."
)


def security_review(_failure, plan, design, proposal, *, decide, profile, artifact_runner=run_agent):
    """CHANGES_REQUIRED ends the run: a real blocker, so never retried."""
    raw = artifact_runner(
        role=profile.instructions(), stage=profile.role, task=_SECURITY_TASK,
        artifacts=review_artifacts(plan, design, proposal),
        required={"criteria", "candidate"}, output_format=REVIEW_FORMAT,
        model=agent_model(profile), decide=decide,
    )
    result = parse_review(raw)
    if result["verdict"] != "PASS":
        raise SystemExit("Blocked by the security review.\n\n" + to_markdown(result))
    return result


def assemble(team_plan, *, decide, review, artifact_runner=run_agent, roster=None):
    """Build the delivery run for a team plan: each job by its assigned agent,
    with chosen specialists around them. Discovery advice reaches the plan and
    design jobs, and assurance advice reaches the implement job; readiness runs
    after review. None of it changes the approval gates. Selecting an agent
    with the security policy also adds a blocking code review."""
    roster = load_profiles() if roster is None else roster
    check(team_plan, slots=available_slots(roster), jobs=JOBS, roster=roster, independent=INDEPENDENT)
    team = {job: roster[key] for job, key in team_plan["assignments"].items()}
    release = release_workflow(decide=decide, review=review, artifact_runner=artifact_runner, team=team)

    def phase(name, inputs):
        steps, outputs = [], ()
        for index, assignment in enumerate(team_plan["crews"][name], start=1):
            profile, task = roster[assignment["agent"]], assignment["task"]
            needed = inputs + outputs

            def action(_failure, *values, profile=profile, task=task, needed=needed):
                evidence = [{"name": n, "contents": v} for n, v in zip(needed, values)]
                return request_report(profile.key, task, evidence, decide=decide, profile=profile)

            output = f"{name}_{index}"
            steps.append(Step(profile.role, needed, output, action, before=f"\nRunning {profile.role}…\n",
                              render=pretty, auto_retryable=True, job=output, agent=profile.key))
            outputs += (output,)
        return steps, outputs

    discovery, found = phase("discovery", ("goal",))
    assurance, assured = phase("assurance", ("approved_plan", "approved_design", "qa_plan"))
    readiness, _ = phase("readiness", ("approved_plan", "qa_plan", "proposal", "review"))
    nodes = list(discovery)
    for node in release:
        job = getattr(node, "job", None)
        if job in ("plan", "design"):
            node = replace(node, inputs=node.inputs + found)
        elif job == "implement":
            nodes += assurance
            node = replace(node, inputs=node.inputs + assured)
        nodes.append(node)
    reviewer = policy_reviewer(team_plan, roster)
    if reviewer:
        nodes.append(Step(SECURITY_REVIEW, ("approved_plan", "approved_design", "proposal"),
                          "security_review",
                          partial(security_review, decide=decide, profile=roster[reviewer],
                                  artifact_runner=artifact_runner),
                          before="\nRunning the security code review…\n", render=pretty,
                          auto_retryable=True, job="security_review", agent=reviewer, kind="check"))
    return (*nodes, *readiness)


def _reason(node):
    """Why a step is in the run, from the host's rules rather than the agent's role."""
    if isinstance(node, Approval):
        return "approval gate"
    if node.job == "team_plan":
        return "bootstrapped controller"
    if node.job == "security_review":
        return "policy check"
    return "staff assignment" if node.job in JOBS else "optional phase"


def describe(nodes):
    """The exact run order a person approves: agents, human gates, and blocking checks."""
    order = []
    for number, node in enumerate(nodes, start=1):
        if isinstance(node, Approval):
            order.append({"step": number, "kind": "gate", "reason": _reason(node),
                          "name": f"Human approval of the {node.artifact}"})
        else:
            order.append({"step": number, "kind": node.kind, "reason": _reason(node),
                          "name": node.name, "job": node.job, "agent": node.agent})
    return order


class ManagedRelease:
    """One run's frozen roster and nodes. The planning nodes and the delivery
    nodes previewed before team approval are the same objects that run."""

    def __init__(self, *, decide, review, artifact_runner=run_agent, roster=None):
        self.roster = load_profiles() if roster is None else roster
        self.controller = self.roster[default_agent("team_plan", self.roster)]
        self.decide, self.review, self.artifact_runner = decide, review, artifact_runner
        self.proposed = None  # (raw PM plan, delivery nodes, execution order)
        self._planning = (
            # Named for the job too: the controller may also hold a delivery seat.
            Step(f"{self.controller.role} — team plan", ("goal",), "team_plan", self.plan_team,
                 before=f"\nAsking the {self.controller.role} to assemble the team…\n",
                 render=self.render_plan, auto_retryable=True, job="team_plan",
                 agent=self.controller.key),
            Approval("team_plan", "approved_team", "Approve this team? [y/N] ",
                     "Stopped. No delivery work was started."),
        )

    def plan_team(self, failure, goal):
        """Returns the PM's validated plan unchanged; the order is presentation only."""
        plan = project_plan(failure, goal, decide=self.decide, profile=self.controller,
                            jobs=JOBS, roster=self.roster, independent=INDEPENDENT)
        nodes = assemble(plan, decide=self.decide, review=self.review,
                         artifact_runner=self.artifact_runner, roster=self.roster)
        self.proposed = (deepcopy(plan), nodes, describe((*self._planning, *nodes)))
        return plan

    def preview(self, plan):
        """What a person sees before approving: the full order, then the plan."""
        return {"execution_order": self.proposed[2], **plan}

    def render_plan(self, plan):
        return pretty(self.preview(plan))

    def planning(self):
        return self._planning

    def approved_nodes(self, approved_team):
        if self.proposed is None or approved_team != self.proposed[0]:
            raise SystemExit("The approved team is not the one proposed. No delivery work was started.")
        return self.proposed[1]
