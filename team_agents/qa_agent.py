"""Propose acceptance checks from approved artifacts; never execute them."""

import json
from copy import deepcopy

from .agent_retry import RetryableAgentError
from .model_config import agent_model
from .profiles import job_profile
from .role_agents import Artifact, run

FIELDS = ("name", "setup", "action", "expected")
QA_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "qa_test_plan",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "criterion_id": {"type": "integer"},
                            **{field: {"type": "string"} for field in FIELDS},
                        },
                        "required": ["criterion_id", *FIELDS],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["checks"],
            "additionalProperties": False,
        },
    },
}
# Managed runs only: the same call also classifies each check for the host that will run it.
FEASIBILITY = ("host_runnable", "unsupported_runtime", "manual_evidence")
RUNTIME_FIELDS = ("feasibility", "feasibility_reason")
RUNTIME_FORMAT = deepcopy(QA_FORMAT)
RUNTIME_FORMAT["json_schema"]["name"] = "qa_runtime_test_plan"
_ITEM = RUNTIME_FORMAT["json_schema"]["schema"]["properties"]["checks"]["items"]
_ITEM["properties"].update(feasibility={"type": "string", "enum": list(FEASIBILITY)},
                           feasibility_reason={"type": "string"})
_ITEM["required"] += list(RUNTIME_FIELDS)
BLOCKED = {"unsupported_runtime": "needs a runtime this host does not support",
           "manual_evidence": "needs manual evidence from a person"}


def parse_plan(raw, count, classified=False):
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise RetryableAgentError("QA did not return a clean JSON test plan.") from None
    if not isinstance(data, dict) or set(data) != {"checks"} or not isinstance(data["checks"], list):
        raise RetryableAgentError("QA returned an invalid test plan.")
    covered = set()
    limit = max(12, count * 3)
    if len(data["checks"]) > limit:
        raise RetryableAgentError("QA proposed too many checks.")
    extra = RUNTIME_FIELDS if classified else ()
    for check in data["checks"]:
        if (not isinstance(check, dict)
                or set(check) != {"criterion_id", *FIELDS, *extra}
                or type(check["criterion_id"]) is not int
                or not 1 <= check["criterion_id"] <= count
                or any(not isinstance(check[field], str) or not check[field].strip()
                       for field in FIELDS)):
            raise RetryableAgentError("QA returned a check with invalid fields or criterion ID.")
        if classified and (check["feasibility"] not in FEASIBILITY
                           or not isinstance(check["feasibility_reason"], str)
                           or (check["feasibility"] != "host_runnable"
                               and not check["feasibility_reason"].strip())):
            raise RetryableAgentError("QA returned a check without a valid feasibility and reason.")
        covered.add(check["criterion_id"])
    missing = sorted(set(range(1, count + 1)) - covered)
    if missing:
        ids = ", ".join(map(str, missing))
        raise RetryableAgentError(f"QA did not propose checks for approved criteria: {ids}.")
    return data


def require_runnable(data, runtime):
    """Stop before implementation if any planned check cannot be shown on this
    host. Nothing is dropped, weakened, or retried: a person changes the plan."""
    blocked = [f"- Check {index} (criterion {check['criterion_id']}, {check['name']}): "
               f"{BLOCKED[check['feasibility']]}: {check['feasibility_reason'].strip()[:300]}"
               for index, check in enumerate(data["checks"], start=1)
               if check["feasibility"] != "host_runnable"]
    if blocked:
        raise SystemExit(
            f"Blocked before implementation: QA can only run checks here as {runtime} These approved "
            "checks cannot be shown that way, so nothing was implemented, run, or published. They were "
            "not dropped or weakened; change the approved plan, or run it where they are supported.\n"
            + "\n".join(blocked))
    return data


def request_plan(plan, design, *, decide, failure=None, artifact_runner=run, profile=None, runtime=None):
    """runtime, in a managed run, describes the only place the checks will run:
    each check is then classified for it, and any that cannot run there blocks."""
    criteria = [
        {"criterion_id": number, "requirement": text}
        for number, text in enumerate(plan["acceptance_criteria"], start=1)
    ]
    if not criteria:
        raise SystemExit("QA needs at least one approved acceptance criterion. Nothing was executed.")
    profile = profile or job_profile("qa_plan")
    artifacts = {
        "requirements": Artifact("Approved scope, numbered criteria, and public interface", {
            "in_scope": plan["in_scope"],
            "out_of_scope": plan["out_of_scope"],
            "criteria": criteria,
            "public_interface": design["interface"],
        })
    }

    task = (
        "Propose at least one black-box check per numbered approved criterion. "
        f"Return no more than {max(12, len(criteria) * 3)} checks. "
        "Describe the checks as plain language, not scripts. No tests are being run."
    )
    if runtime is not None:
        task += (
            " Also classify each check for the only place it will run: " + runtime + " Set feasibility "
            "to host_runnable only if the check, unchanged, can be shown by such runs of the candidate; "
            "unsupported_runtime if it needs anything else (a browser, network, database server, "
            "installed package, or other service); manual_evidence if it needs a person's judgment, "
            "clickthrough, or sign-off. Give a feasibility_reason for any check that is not "
            "host_runnable. Never drop or weaken a check to make it fit: any check that is not "
            "host_runnable stops the run before implementation."
        )
    if failure is not None:
        task += " Prior failure: " + str(failure).split(" (request ID:", 1)[0]
    raw = artifact_runner(
        role=profile.instructions(), stage=profile.role, task=task, artifacts=artifacts,
        required={"requirements"}, output_format=QA_FORMAT if runtime is None else RUNTIME_FORMAT,
        model=agent_model(profile, "LAB_QA_MODEL"), decide=decide,
    )
    if runtime is None:
        return parse_plan(raw, len(criteria))
    return require_runnable(parse_plan(raw, len(criteria), classified=True), runtime)

def propose(plan, design, *, decide, retry):
    return retry.run("QA", lambda failure: request_plan(plan, design, decide=decide, failure=failure))
