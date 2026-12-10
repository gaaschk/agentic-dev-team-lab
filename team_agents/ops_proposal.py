"""Export a data-only Operations proposal for review in a separate PR.

The command does not apply the change, create a branch, access GitHub or
contact a model. The same trusted checker validates the policy at runtime.
"""
import argparse
from difflib import unified_diff
import json
from pathlib import Path
import re

from .crew_metrics import CrewMetrics, stage_group
from .recovery_policy import HARD_CEILING, POLICY_PATH, POLICY_RELATIVE, cap_from_text


def propose(metrics, stage, requested, baseline):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+~-]{0,199}", requested):
        raise ValueError("Invalid requested route.")
    current = cap_from_text(baseline)
    estimate = metrics.recommend(stage, requested, 240, ceiling=HARD_CEILING)
    if estimate is None or estimate["timeout"] < current + 15:
        return None
    target = estimate["timeout"]
    policy = json.dumps({"version": 1, "adaptive_timeout_cap_seconds": target}, indent=2) + "\n"
    if cap_from_text(policy) != target:
        raise ValueError("Generated policy failed the runtime validator.")
    # Always target the one reviewed policy file. Evidence contains no input/output text.
    patch = "".join(unified_diff(baseline.splitlines(keepends=True), policy.splitlines(keepends=True),
                                 "a/" + POLICY_RELATIVE, "b/" + POLICY_RELATIVE))
    return {"summary": f"Raise the adaptive deadline ceiling from {current}s to {target}s.",
            "evidence": {"stage_family": stage_group(stage), "requested": requested, **estimate},
            "limits": "No policy or permissions changed. Retest in a separate branch before merging.",
            "verification_command": "python -m unittest discover -s tests -p 'test_crew_metrics.py'",
            "patch": patch}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", type=Path, required=True, help="Local, host-owned crew metrics database")
    parser.add_argument("--stage", required=True, help="Run stage to inspect")
    parser.add_argument("--route", required=True, help="Requested Smart Router route")
    args = parser.parse_args()
    try:
        baseline = POLICY_PATH.read_text(encoding="utf-8")
        report = propose(CrewMetrics(args.metrics), args.stage, args.route, baseline)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Could not prepare review bundle: {exc}\n")
    print(json.dumps(report or {"summary": "No defensible cap change from current observations."}, indent=2))


if __name__ == "__main__":
    main()

