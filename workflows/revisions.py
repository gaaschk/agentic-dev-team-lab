"""Repeat implementation and its downstream checks, not approved planning."""

from copy import deepcopy
from dataclasses import replace

from .runner import Step, execute_node, prepare


def run_delivery(nodes, initial, *, revise=None, **controls):
    """Return only after every node passes. A quality review can request changes;
    rejected approvals and raised policy blockers still stop immediately."""
    nodes, state = prepare(nodes, initial)
    implement_at = next((i for i, node in enumerate(nodes)
                         if isinstance(node, Step) and node.job == "implement"), len(nodes))
    for node in nodes[:implement_at]:
        execute_node(node, state, **controls)
    checkpoint = deepcopy(state)
    feedback = None

    while True:
        state = deepcopy(checkpoint)
        for original in nodes[implement_at:]:
            node = original
            if feedback is not None and node is nodes[implement_at]:
                action = node.action

                def retry_implementation(failure, *inputs):
                    return action(failure, *inputs, deepcopy(feedback))

                node = replace(node, action=retry_implementation)
            execute_node(node, state, **controls)
            if not isinstance(node, Step) or node.kind != "check":
                continue
            verdict = state[node.output].get("verdict")
            if verdict == "PASS":
                continue
            if verdict == "NOT_RUN":  # no revision can make a missing runtime or unsupported check pass
                raise SystemExit(f"{node.name}: a required check could not run (NOT_RUN). "
                                 "Nothing was published.")
            if verdict != "CHANGES_REQUIRED":
                raise SystemExit(f"No valid verdict from {node.name}. Nothing was published.")
            if revise is None or "proposal" not in state:
                raise SystemExit(f"Changes required by {node.name}. Nothing was published.")
            feedback = {"review_feedback": {"reviewer": node.name, "result": state[node.output],
                                            "rejected_proposal": state["proposal"]}}
            revise(node)
            break
        else:
            return state
