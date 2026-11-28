"""Assemble a reviewable team without giving a model execution authority."""

import json

from .agent_retry import RetryableAgentError
from .model_config import agent_model
from .profiles import CREW_PHASES, default_agent, load_profiles

LIFECYCLES = {
    "lean": "Direct release path; use only optional advisory work justified by risk.",
    "discovery-first": "Resolve product uncertainty with at least one discovery phase assignment.",
    "verification-first": "Address verification risk with at least one assurance phase assignment before the preview.",
}
SECURITY_POLICY = "defensive_security_review"


def available_slots(roster=None):
    roster = load_profiles() if roster is None else roster
    return {
        phase: {key: profile.goal for key, profile in roster.items()
                if profile.crew_phase in (None, phase)}
        for phase in CREW_PHASES
    }


def response_format(slots, jobs=(), roster=()):
    # One named array per phase prevents duplicate crew blocks. An unused crew
    # is simply an empty array, not a malformed or partially specified object.
    phases = {}
    for phase in CREW_PHASES:
        agents = sorted(slots[phase])
        agent_field = {"type": "string"}
        if agents:
            agent_field["enum"] = agents
        phases[phase] = {
            "type": "array",
            **({} if agents else {"maxItems": 0}),
            "items": {
                "type": "object",
                "properties": {"agent": agent_field, "task": {"type": "string"}},
                "required": ["agent", "task"],
                "additionalProperties": False,
            },
        }
    assignee = {"type": "string", "enum": sorted(roster)}
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "managed_release_plan",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "sdlc": {"type": "string", "enum": list(LIFECYCLES)},
                    "rationale": {"type": "string"},
                    "assignments": {"type": "object",
                                    "properties": {job: assignee for job in jobs},
                                    "required": list(jobs), "additionalProperties": False},
                    "crews": {"type": "object", "properties": phases, "required": list(CREW_PHASES),
                              "additionalProperties": False},
                },
                "required": ["sdlc", "rationale", "assignments", "crews"],
                "additionalProperties": False,
            },
        },
    }


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _invalid(reason):
    raise RetryableAgentError(f"Project Manager plan: {reason}.")


def _unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            _invalid("JSON repeats a field; each crew phase must appear once")
        obj[key] = value
    return obj


def check(plan, *, slots, jobs, roster, independent):
    """Host rules for a parsed plan. Also re-run on the approved plan."""
    if not isinstance(plan, dict) or not {"sdlc", "rationale", "assignments", "crews"} <= set(plan):
        _invalid("expected sdlc, rationale, assignments, and crews")
    if not _text(plan["sdlc"]) or plan["sdlc"] not in LIFECYCLES:
        _invalid("sdlc must be lean, discovery-first, or verification-first")
    if not _text(plan["rationale"]) or len(plan["rationale"]) > 1500:
        _invalid("rationale must be nonempty and at most 1500 characters")
    assignments = plan["assignments"]
    if not isinstance(assignments, dict) or set(assignments) != set(jobs):
        _invalid("assignments must name an agent for exactly these jobs: " + ", ".join(jobs))
    for job in jobs:
        if not _text(assignments[job]) or assignments[job] not in roster:
            _invalid(f"assignments.{job} needs an agent ID from the roster")
    for checker, author in independent.items():
        if assignments[checker] == assignments[author]:
            _invalid(f"assignments.{checker} cannot be the {author} agent; no one reviews their own work")
    crews = plan["crews"]
    if not isinstance(crews, dict) or set(crews) != set(CREW_PHASES):
        _invalid("crews must contain exactly discovery, assurance, and readiness arrays")
    seen = set()
    for job in jobs:
        if assignments[job] in seen:
            _invalid(f"assignments.{job} repeats an agent; each agent may hold only one seat")
        seen.add(assignments[job])
    for phase in CREW_PHASES:
        members = crews[phase]
        if not isinstance(members, list):
            _invalid(f"crews.{phase} must be an array of assignments")
        for i, member in enumerate(members, start=1):
            field = f"crews.{phase}, assignment {i}"
            if not isinstance(member, dict) or set(member) != {"agent", "task"}:
                _invalid(f"{field} must contain exactly agent and task")
            agent, task = member["agent"], member["task"]
            if not _text(agent) or agent not in slots[phase]:
                _invalid(f"{field} needs an agent ID from the {phase} roster")
            if agent in seen:
                _invalid(f"{field} repeats an agent; each agent may hold only one seat")
            if not _text(task) or len(task) > 800:
                _invalid(f"{field} needs a nonempty task of at most 800 characters")
            seen.add(agent)
    required_phase = {"discovery-first": "discovery", "verification-first": "assurance"}.get(plan["sdlc"])
    if required_phase and not crews[required_phase]:
        _invalid(f"{plan['sdlc']} requires at least one assignment in crews.{required_phase}")
    policy_reviewer(plan, roster)
    return plan


def policy_reviewer(plan, roster, author_job="implement", review_job="review"):
    """Selecting any agent whose Markdown carries the defensive security policy
    adds a blocking security review after implementation; None if not triggered.
    The first such selected agent that did not write the code runs it. If the
    only one wrote the code, the independently assigned reviewer runs it."""
    selected = [member["agent"] for phase in CREW_PHASES for member in plan["crews"][phase]]
    selected += list(plan["assignments"].values())
    marked = [key for key in selected if SECURITY_POLICY in roster[key].policies]
    if not marked:
        return None
    author = plan["assignments"][author_job]
    eligible = [key for key in marked if key != author]
    return eligible[0] if eligible else plan["assignments"][review_job]


def validate(raw, *, slots, jobs, roster, independent):
    try:
        plan = json.loads(raw, object_pairs_hook=_unique_fields)
    except (TypeError, ValueError):
        raise RetryableAgentError("Project Manager did not return clean plan JSON.") from None
    if not isinstance(plan, dict) or set(plan) != {"sdlc", "rationale", "assignments", "crews"}:
        _invalid("expected exactly sdlc, rationale, assignments, and crews")
    return check(plan, slots=slots, jobs=jobs, roster=roster, independent=independent)


def project_plan(failure, goal, *, decide, profile, jobs, roster, independent):
    """jobs maps each host job to its contract; roster is the run's frozen catalog."""
    available = available_slots(roster)
    task = (
        "Select an SDLC, an agent for every release job, and every optional phase agent this brief "
        "needs, and no others: consider the whole roster. Return assignments with exactly one roster "
        "agent ID per job; the defaults are suggestions. Discovery happens before the plan job; "
        "assurance happens after qa_plan and before implement; readiness happens after review. "
        "Return a crews object with exactly three keys: discovery, assurance, readiness. "
        "Use an empty array for any unused phase. Each used phase has one "
        "object with agent and task per chosen agent. Use only the exact agent IDs shown. "
        "Each agent may hold only one seat: one job or one phase assignment. "
        + "".join(f"The {author} agent may not do {checker}. " for checker, author in independent.items())
        + f"Selecting any agent with the {SECURITY_POLICY} policy, in any seat, adds a blocking "
        "security review after implementation. A selected policy agent that did not implement runs "
        "it; if the only one implemented, the review agent runs it instead. "
        "Discovery-first requires discovery; verification-first requires assurance. Return only JSON."
        "\n\n" + json.dumps({
            "brief": goal, "lifecycles": LIFECYCLES,
            "jobs": {job: {"contract": contract, "default": default_agent(job, roster)}
                     for job, contract in jobs.items()},
            "roster": {key: {"title": p.role, "goal": p.goal,
                             **({"policies": list(p.policies)} if p.policies else {})}
                       for key, p in roster.items()},
            "available_roles": available,
        })
    )
    if failure:
        task += "\nCorrect the prior failure: " + str(failure).split(" (request ID:", 1)[0]
    raw = decide(profile.instructions(), task, stage=profile.role,
                 model=agent_model(profile, "LAB_PROJECT_MANAGER_MODEL"),
                 response_format=response_format(available, jobs, roster))
    return validate(raw, slots=available, jobs=jobs, roster=roster, independent=independent)
