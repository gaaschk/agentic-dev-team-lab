"""Export a data-only Operations proposal for review in a separate PR.

Verification can apply the change in a disposable snapshot only. It never
changes the checkout, creates a branch, accesses GitHub or calls a model.
"""
import argparse
from difflib import unified_diff
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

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
            "base_policy_sha256": hashlib.sha256(baseline.encode()).hexdigest(),
            "proposed_policy_sha256": hashlib.sha256(policy.encode()).hexdigest(),
            "verification_command": "python -m unittest discover -s tests -p 'test_crew_metrics.py'",
            "patch": patch}


def verify(report):
    """Check the exact patch in an archived, local-only copy of committed HEAD."""
    source = POLICY_PATH.parent.parent
    env = {"PATH": os.environ.get("PATH", os.defpath), "PYTHONDONTWRITEBYTECODE": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

    def command(cwd, *args, stdin=None):
        try:
            result = subprocess.run(args, cwd=cwd, env=env, input=stdin, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, timeout=60, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Policy proposal did not pass the isolated Git or regression check.") from exc
        return result.stdout

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    base = command(source, "git", "rev-parse", "--verify", "HEAD").decode().strip()
    archive = command(source, "git", "archive", "--format=tar", base)
    with TemporaryDirectory(prefix="dev-team-policy-review-") as tmp:
        isolated = Path(tmp)
        with tarfile.open(fileobj=io.BytesIO(archive)) as snapshot:
            snapshot.extractall(isolated, filter="data")
        policy = isolated / POLICY_RELATIVE
        if digest(policy) != report["base_policy_sha256"]:
            raise ValueError("The installed policy differs from committed HEAD; use a clean release checkout.")
        command(isolated, "git", "apply", "--include=" + POLICY_RELATIVE, "-", stdin=report["patch"].encode())
        if digest(policy) != report["proposed_policy_sha256"]:
            raise ValueError("The applied policy does not match the proposed policy.")
        if cap_from_text(policy.read_text(encoding="utf-8")) != report["evidence"]["timeout"]:
            raise ValueError("The staged timeout does not match its evidence.")
        command(isolated, sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
                "-p", "test_crew_metrics.py")
        return {"verified": True, "base_commit": base, "policy_sha256": digest(policy),
                "scope": "Isolated policy validator and crew metrics regression. Not applied or published."}


def pr_draft(report):
    """Render a fixed, copyable PR handoff after isolated verification succeeds."""
    result = verify(report)
    patch = report["patch"]
    evidence = report["evidence"]
    base = result["base_commit"]
    patch_digest = hashlib.sha256(patch.encode()).hexdigest()
    # Only bounded aggregates go in publishable prose. Route/model names and
    # raw metrics stay in the operator's local report.
    return {
        "title": report["summary"].removesuffix("."),
        "body": (
            f"## Proposed change\n{report['summary']} Only `{POLICY_RELATIVE}` changes.\n\n"
            f"## Evidence\n{evidence['stage_family'].capitalize()} stage: "
            f"{evidence['samples']} verified successful calls; measured p95 {evidence['p95']}s. "
            "This adjusts the adaptive ceiling, not the default timeout.\n\n"
            f"## Verification\nIsolated policy validator and crew metrics regression passed against "
            f"`{base}`.\n\n"
            "## Review and rollback\nApply on a separate branch from the tested base. If the base "
            "changes, regenerate and verify the draft. To roll back after merging, revert the policy "
            "commit. This command does not apply, publish, or deploy the proposal."
        ),
        "patch": patch,
        "base_commit": base,
        "patch_sha256": patch_digest,
        "base_policy_sha256": report["base_policy_sha256"],
        "proposed_policy_sha256": result["policy_sha256"],
        "verification_command": report["verification_command"],
    }



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", type=Path, required=True, help="Local, host-owned crew metrics database")
    parser.add_argument("--stage", required=True, help="Run stage to inspect")
    parser.add_argument("--route", required=True, help="Requested Smart Router route")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true", help="Test the exact patch in a disposable HEAD snapshot")
    mode.add_argument("--pr-draft", action="store_true",
                      help="Verify the patch and emit separate PR prose and patch fields; do not publish")
    args = parser.parse_args()
    try:
        baseline = POLICY_PATH.read_text(encoding="utf-8")
        report = propose(CrewMetrics(args.metrics), args.stage, args.route, baseline)
        if report and args.pr_draft:
            report = pr_draft(report)
        elif report and args.verify:
            report["verification"] = verify(report)
    except (OSError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
        parser.exit(2, f"Could not prepare review bundle: {exc}\n")
    print(json.dumps(report or {"summary": "No defensible cap change from current observations."}, indent=2))


if __name__ == "__main__":
    main()

