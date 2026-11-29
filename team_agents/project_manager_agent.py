"""Compose a reviewable run from registered steps without giving a model execution authority."""

import json
import re

from .agent_retry import RetryableAgentError
from .model_config import agent_model
from .profiles import CREW_PHASES, default_agent, load_profiles
from .sdlc_catalog import PATTERNS, SOURCES, VERSION, selectable

SECURITY_POLICY = "defensive_security_review"
FIELDS = {"catalog_version", "comparison", "rationale", "tradeoffs", "assignments", "steps"}
STEP_FIELDS = {"id", "type", "pattern", "agent", "task", "inputs", "feeds", "budget"}
STEP_TYPES = {
    "advise": "The agent reports advice on its inputs. It may feed plan, design, or implement as "
              "advice; it never changes approved scope.",
    "prototype": "The agent proposes a throwaway file preview to retire uncertainty before plan, "
                 "reading only goal or earlier pre-plan steps. It is never reviewed, run, or "
                 "published; only a gate may take it as input, and that gate must feed plan.",
    "gate": "A person accepts or rejects exactly one input; rejecting stops the run. An "
            "autonomous web run accepts it without asking, like every project approval. It may not read review or anything after it. "
            "Host step: agent must be empty.",
    "review": "The agent reviews the final exact proposal against the approved plan and design; its "
              "PASS is required to publish. Inputs must be exactly [\"proposal\"]. Reviews run one "
              "after another, never concurrently.",
    "check": "The run's host checker. On [\"baseline\"] it must fail, showing the defect (budget 0). "
             "On [\"proposal\"] implement gets the checker's real failures and revises, up to budget "
             "attempts in total; the final exact proposal must PASS to publish. Host step: agent "
             "must be empty. Only offered when this run has a checker.",
}
AGENT_STEPS = {"advise", "prototype", "review"}
# Where each artifact becomes available, in the order the release produces them.
RANKS = {"goal": 0, "baseline": 0, "approved_plan": 1, "approved_design": 2, "qa_plan": 3,
         "proposal": 4, "review": 5}
# A step may feed a job only if everything it reads exists before that job runs.
FEEDS = {"plan": 0, "design": 1, "implement": 3}
LIMITS = {"steps": 8, "inputs": 4, "budget": 3, "task": 800, "reason": 600,
          "rationale": 1500, "tradeoffs": 1000}
RESERVED = {*RANKS, "plan", "design", "implement", "qa_verify", "security_review", "team_plan",
            "approved_team"}
STEP_ID = re.compile(r"[a-z][a-z0-9_]{0,23}\Z")


def phase(rank):
    """The optional phase a step falls in, from what it reads: before the plan,
    between the plan and implementation, or once proposed code exists."""
    return CREW_PHASES[0 if rank == 0 else 1 if rank <= 3 else 2]


def step_ranks(steps):
    ranks = dict(RANKS)
    for step in steps:
        ranks[step["id"]] = max(ranks[name] for name in step["inputs"])
    return ranks


def available_slots(roster=None):
    roster = load_profiles() if roster is None else roster
    return {
        phase: {key: profile.goal for key, profile in roster.items()
                if profile.crew_phase in (None, phase)}
        for phase in CREW_PHASES
    }


def step_types(checker=None):
    return [kind for kind in STEP_TYPES if kind != "check" or checker is not None]


def response_format(slots, jobs=(), roster=(), checker=None):
    text = {"type": "string"}
    strings = {"type": "array", "items": text}
    assignee = {"type": "string", "enum": sorted(roster)}
    step = {
        "type": "object",
        "properties": {
            "id": text, "type": {"type": "string", "enum": step_types(checker)},
            "pattern": {"type": "string", "enum": [p for p in PATTERNS if selectable(p)]},
            "agent": {"type": "string", "enum": ["", *sorted(roster)]},
            "task": text, "inputs": strings,
            "feeds": {"type": "array", "items": {"type": "string", "enum": list(FEEDS)}},
            "budget": {"type": "integer"},
        },
        "required": sorted(STEP_FIELDS),
        "additionalProperties": False,
    }
    compared = {
        "type": "object",
        "properties": {"pattern": {"type": "string", "enum": list(PATTERNS)},
                       "decision": {"type": "string", "enum": ["use", "reject", "defer"]},
                       "reason": text},
        "required": ["pattern", "decision", "reason"],
        "additionalProperties": False,
    }
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "managed_release_plan",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "catalog_version": {"type": "string", "enum": [VERSION]},
                    "comparison": {"type": "array", "items": compared},
                    "rationale": text, "tradeoffs": text,
                    "assignments": {"type": "object",
                                    "properties": {job: assignee for job in jobs},
                                    "required": list(jobs), "additionalProperties": False},
                    "steps": {"type": "array", "items": step},
                },
                "required": sorted(FIELDS),
                "additionalProperties": False,
            },
        },
    }


def _text(value, limit=None):
    return isinstance(value, str) and bool(value.strip()) and (limit is None or len(value) <= limit)


def _invalid(reason):
    raise RetryableAgentError(f"Project Manager plan: {reason}.")


def _unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            _invalid("JSON repeats a field")
        obj[key] = value
    return obj


def _comparison(plan):
    """The patterns the PM weighed. Returns those it chose to use."""
    entries = plan["comparison"]
    if not isinstance(entries, list) or not 2 <= len(entries) <= len(PATTERNS):
        _invalid("comparison must weigh at least two catalog patterns")
    used, named = set(), set()
    for i, entry in enumerate(entries, start=1):
        field = f"comparison[{i}]"
        if not isinstance(entry, dict) or set(entry) != {"pattern", "decision", "reason"}:
            _invalid(f"{field} must contain exactly pattern, decision, and reason")
        name, decision, reason = entry["pattern"], entry["decision"], entry["reason"]
        if not isinstance(name, str) or name not in PATTERNS or name in named:
            _invalid(f"{field}.pattern must be a catalog pattern named once")
        named.add(name)
        if decision not in ("use", "reject", "defer"):
            _invalid(f"{field}.decision must be use, reject, or defer")
        if not _text(reason, LIMITS["reason"]):
            _invalid(f"{field}.reason must be nonempty and at most {LIMITS['reason']} characters")
        card = PATTERNS[name]
        if reason.strip().casefold() in {card[k].casefold() for k in ("summary", "fit", "poor_fit")}:
            _invalid(f"{field}.reason must explain this brief, not repeat the catalog")
        if decision == "use":
            if not selectable(name):
                _invalid(f"{field}: {name} is knowledge only here; reject or defer it")
            used.add(name)
    if not used:
        _invalid("comparison must use at least one pattern")
    return used


def _steps(plan, used, *, slots, roster, checker, seated):
    steps = plan["steps"]
    if not isinstance(steps, list) or len(steps) > LIMITS["steps"]:
        _invalid(f"steps must be an array of at most {LIMITS['steps']} steps")
    ranks = dict(RANKS)
    if checker is None or checker.baseline is None:
        del ranks["baseline"]
    kinds = {}
    for i, step in enumerate(steps, start=1):
        field = f"steps[{i}]"
        if not isinstance(step, dict) or set(step) != STEP_FIELDS:
            _invalid(f"{field} must contain exactly " + ", ".join(sorted(STEP_FIELDS)))
        sid, kind, pattern, agent = step["id"], step["type"], step["pattern"], step["agent"]
        inputs, feeds, budget = step["inputs"], step["feeds"], step["budget"]
        if not isinstance(sid, str) or not STEP_ID.fullmatch(sid) or sid in RESERVED or sid in kinds:
            _invalid(f"{field}.id must be a new short snake_case name, not a job or artifact")
        if kind not in step_types(checker):
            _invalid(f"{field}.type must be one of " + ", ".join(step_types(checker))
                     + ("" if checker else "; this run has no checker, so defer check-based patterns"))
        if not isinstance(pattern, str) or pattern not in used or kind not in PATTERNS[pattern]["steps"]:
            _invalid(f"{field} must serve a pattern marked use whose recipe includes {kind}")
        if not _text(step["task"], LIMITS["task"]):
            _invalid(f"{field}.task must be nonempty and at most {LIMITS['task']} characters")
        if (not isinstance(inputs, list) or not 1 <= len(inputs) <= LIMITS["inputs"]
                or len(set(map(str, inputs))) != len(inputs)
                or any(not isinstance(name, str) or name not in ranks for name in inputs)):
            _invalid(f"{field}.inputs must name 1 to {LIMITS['inputs']} of: " + ", ".join(ranks))
        rank = max(ranks[name] for name in inputs)
        if (not isinstance(feeds, list) or len(set(map(str, feeds))) != len(feeds)
                or any(not isinstance(job, str) or job not in FEEDS for job in feeds)):
            _invalid(f"{field}.feeds may name only plan, design, or implement, once each")
        for job in feeds:
            if kind not in ("advise", "gate"):
                _invalid(f"{field}: only advise and gate steps may feed a job")
            if rank > FEEDS[job]:
                _invalid(f"{field} reads something that only exists after {job} runs, so it cannot feed {job}")
        if not isinstance(budget, int) or isinstance(budget, bool):
            _invalid(f"{field}.budget must be an integer")
        for name in inputs:
            if kinds.get(name) == "prototype" and kind != "gate":
                _invalid(f"{field}: only a gate may take a prototype as input")
        if kind == "check":
            if inputs not in (["baseline"], ["proposal"]):
                _invalid(f"{field}: a check reads exactly baseline or proposal")
            if any(kinds[s["id"]] == "check" and s["inputs"] == inputs for s in steps[:i - 1]):
                _invalid(f"{field}: only one check per target")
            low = 1 if inputs == ["proposal"] else 0
            high = LIMITS["budget"] if inputs == ["proposal"] else 0
            if not low <= budget <= high:
                _invalid(f"{field}.budget must be {low}" + (f" to {high}" if high != low else ""))
        elif budget != 0:
            _invalid(f"{field}.budget must be 0 for a {kind} step")
        if kind == "gate" and len(inputs) != 1:
            _invalid(f"{field}: a gate approves exactly one input")
        # Publication follows the last passing check, right after review, so a
        # later gate could not hold anything back.
        if kind == "gate" and rank >= RANKS["review"]:
            _invalid(f"{field}: a gate cannot read review or anything after it; gate earlier")
        if kind == "prototype" and rank != 0:
            _invalid(f"{field}: a prototype must come before plan, reading only goal or earlier pre-plan steps")
        if kind == "review" and inputs != ["proposal"]:
            _invalid(f"{field}: a review reads exactly the proposal")
        if kind in AGENT_STEPS:
            where = phase(rank)
            if not _text(agent) or agent not in roster:
                _invalid(f"{field}.agent needs an agent ID from the roster")
            if agent not in slots[where]:
                _invalid(f"{field}.agent {agent} works only in the {roster[agent].crew_phase} phase; "
                         f"this step's inputs place it in {where}")
            if agent in seated:
                _invalid(f"{field} repeats an agent; each agent may hold only one seat")
            seated.add(agent)
        elif agent != "":
            _invalid(f"{field}.agent must be empty: the host runs {kind} steps")
        kinds[sid] = kind
        ranks[sid] = rank

    for step in steps:
        if step["type"] == "prototype" and not any(
                s["type"] == "gate" and s["inputs"] == [step["id"]] and "plan" in s["feeds"]
                for s in steps):
            _invalid(f"prototype {step['id']} needs a gate that reads it and feeds plan")

    def has(pattern, kind, test=lambda s: True):
        return any(s["pattern"] == pattern and s["type"] == kind and test(s) for s in steps)

    required = {
        "test_first_fix": (has("test_first_fix", "check", lambda s: s["inputs"] == ["baseline"])
                           and has("test_first_fix", "check", lambda s: s["inputs"] == ["proposal"]),
                           "a check on baseline and a check on proposal"),
        "discovery_prototype": (has("discovery_prototype", "prototype"), "a prototype and its gate"),
        "thin_slices": (any(s["pattern"] == "thin_slices" and "plan" in s["feeds"] for s in steps),
                        "a step that scopes the slice and feeds plan"),
        "independent_review": (has("independent_review", "review"), "at least one review step"),
        "rehearsed_migration": (has("rehearsed_migration", "gate",
                                    lambda s: kinds.get(s["inputs"][0]) in ("check", "advise")),
                                "a gate on rehearsal or rollback evidence from a check or advise step"),
        "incident_to_intent": (has("incident_to_intent", "advise", lambda s: "plan" in s["feeds"]),
                               "advice that restates the incident and feeds plan"),
    }
    for pattern in sorted(used):
        met, needs = required.get(pattern, (True, ""))
        if not met:
            _invalid(f"{pattern} is marked use but its evidence is missing: {needs}")


def check(plan, *, slots, jobs, roster, independent, checker=None):
    """Host rules for a parsed plan. Also re-run on the approved plan."""
    if not isinstance(plan, dict) or set(plan) != FIELDS:
        _invalid("expected exactly " + ", ".join(sorted(FIELDS)))
    if plan["catalog_version"] != VERSION:
        _invalid(f"catalog_version must be {VERSION}")
    for name in ("rationale", "tradeoffs"):
        if not _text(plan[name], LIMITS[name]):
            _invalid(f"{name} must be nonempty and at most {LIMITS[name]} characters")
    assignments = plan["assignments"]
    if not isinstance(assignments, dict) or set(assignments) != set(jobs):
        _invalid("assignments must name an agent for exactly these jobs: " + ", ".join(jobs))
    for job in jobs:
        if not _text(assignments[job]) or assignments[job] not in roster:
            _invalid(f"assignments.{job} needs an agent ID from the roster")
    for checker_job, author in independent.items():
        if assignments[checker_job] == assignments[author]:
            _invalid(f"assignments.{checker_job} cannot be the {author} agent; no one reviews their own work")
    seated = set()
    for job in jobs:
        if assignments[job] in seated:
            _invalid(f"assignments.{job} repeats an agent; each agent may hold only one seat")
        seated.add(assignments[job])
    used = _comparison(plan)
    _steps(plan, used, slots=slots, roster=roster, checker=checker, seated=seated)
    policy_reviewer(plan, roster)
    return plan


def policy_reviewer(plan, roster, author_job="implement", review_job="review"):
    """Selecting any agent whose Markdown carries the defensive security policy
    adds a blocking security review after implementation; None if not triggered.
    The first such selected agent that did not write the code runs it. If the
    only one wrote the code, the independently assigned reviewer runs it."""
    selected = [step["agent"] for step in plan["steps"] if step["agent"]]
    selected += list(plan["assignments"].values())
    marked = [key for key in selected if SECURITY_POLICY in roster[key].policies]
    if not marked:
        return None
    author = plan["assignments"][author_job]
    eligible = [key for key in marked if key != author]
    return eligible[0] if eligible else plan["assignments"][review_job]


def validate(raw, *, slots, jobs, roster, independent, checker=None):
    try:
        plan = json.loads(raw, object_pairs_hook=_unique_fields)
    except (TypeError, ValueError):
        raise RetryableAgentError("Project Manager did not return clean plan JSON.") from None
    return check(plan, slots=slots, jobs=jobs, roster=roster, independent=independent, checker=checker)


def project_plan(failure, goal, *, decide, profile, jobs, roster, independent, checker=None):
    """jobs maps each host job to its contract; roster is the run's frozen catalog;
    checker is the run's host-owned check, or None when there is none."""
    available = available_slots(roster)
    task = (
        "Compare the catalog patterns that could apply to this brief, then compose a bounded plan. "
        "In comparison, weigh at least two patterns and give each a decision (use, reject, defer) "
        "with a reason tied to this brief; at least one must be used. Knowledge-only patterns can "
        "only be rejected or deferred. Assign one roster agent to every release job; the defaults "
        "are suggestions. The jobs always run in order with their approvals: plan, human approval, "
        "design, human approval, qa_plan, implement, QA Verify (by the qa_plan agent), review. "
        "Add steps only where a used pattern "
        "needs them, each from that pattern's recipe; an empty steps array is valid. A step's "
        "inputs come from goal, approved_plan, approved_design, qa_plan, proposal, review, "
        + ("baseline, " if checker is not None and checker.baseline is not None else "")
        + "or an earlier step's id; it runs as soon as they exist. feeds passes an advise or gate "
        "output to plan, design, or implement as advice, only if its inputs exist before that job. "
        f"Agents with a phase may only take steps whose inputs place them in it. At most "
        f"{LIMITS['steps']} steps; check budget at most {LIMITS['budget']}. Each agent may hold only "
        "one seat: one job or one step. "
        + "".join(f"The {author} agent may not do {c}. " for c, author in independent.items())
        + f"Selecting any agent with the {SECURITY_POLICY} policy, in any seat, adds a blocking "
        "security review after implementation. In tradeoffs, say what this plan costs and what it "
        "buys. You are proposing, not approving or executing. Return only JSON."
        "\n\n" + json.dumps({
            "brief": goal, "catalog_version": VERSION, "patterns": PATTERNS, "sources": SOURCES,
            "step_types": {kind: STEP_TYPES[kind] for kind in step_types(checker)},
            "checker": ({"name": checker.name, "verifies": checker.description,
                         "baseline_available": checker.baseline is not None}
                        if checker is not None else
                        "none: no check can run in this run; defer patterns that need one"),
            "jobs": {job: {"contract": contract, "default": default_agent(job, roster)}
                     for job, contract in jobs.items()},
            "roster": {key: {"title": p.role, "goal": p.goal,
                             **({"phase": p.crew_phase} if p.crew_phase else {}),
                             **({"policies": list(p.policies)} if p.policies else {})}
                       for key, p in roster.items()},
        })
    )
    if failure:
        task += "\nCorrect the prior failure: " + str(failure).split(" (request ID:", 1)[0]
    raw = decide(profile.instructions(), task, stage=profile.role,
                 model=agent_model(profile, "LAB_PROJECT_MANAGER_MODEL"),
                 response_format=response_format(available, jobs, roster, checker))
    return validate(raw, slots=available, jobs=jobs, roster=roster, independent=independent,
                    checker=checker)
