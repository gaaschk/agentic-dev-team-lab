"""Host-supplied integration checks for feature crew previews."""
import hashlib
import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from team_agents import qa_verify
from team_agents.agent_retry import RetryableAgentError
from team_agents.candidate_store import candidate_digest


def select_suite(example, checks):
    if example == "loan-browser-pilot":
        from .browser_qa import LoanBrowserSuite
        return LoanBrowserSuite()
    return IntegrationSuite(checks) if checks is not None else None


class IntegrationSuite:
    scope = "Host-supplied offline Python CLI integration checks; no deployment checks."

    def __init__(self, checks):
        if not isinstance(checks, list) or not 1 <= len(checks) <= 12:
            raise ValueError("Integration suite needs 1–12 checks.")
        checks = deepcopy(checks)
        names = set()
        self.checks = []
        for index, check in enumerate(checks, 1):
            if not isinstance(check, dict) or set(check) != {"name", "owners", "invocations"}:
                raise ValueError("Integration checks need name, owners, and invocations.")
            name, owners, runs = check["name"], check["owners"], check["invocations"]
            if (not isinstance(name, str) or not name.strip() or len(name) > 100 or name in names
                    or not isinstance(owners, list) or not 1 <= len(owners) <= 6
                    or any(not isinstance(owner, str) or not owner.strip() for owner in owners)
                    or len(set(owners)) != len(owners)
                    or not isinstance(runs, list)):
                raise ValueError("Invalid or duplicate integration check name or owners.")
            names.add(name)
            entrypoints = {r["entrypoint"] for r in runs if isinstance(r, dict)
                           and isinstance(r.get("entrypoint"), str)}
            mapping = {"check_index": index, "supported": True, "reason": "", "invocations": runs}
            # Use the same input contract as the existing offline Python verifier.
            try:
                qa_verify.parse_mapping(json.dumps({"checks": [
                    {**mapping, "check_index": 1}]}), 1, entrypoints)
            except RetryableAgentError as exc:
                raise ValueError(f"{name}: {exc}") from None
            self.checks.append((name, tuple(owners), entrypoints, mapping))
        self.digest = hashlib.sha256(json.dumps(checks, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    @property
    def owners(self):
        return {owner for _, owners, _, _ in self.checks for owner in owners}

    def run(self, files, *, check_stop=lambda: None):
        files = deepcopy(files)
        identifiers = {"candidate_digest": candidate_digest(files), "suite_digest": self.digest}
        blocked = qa_verify.runtime_problem(check_stop)
        if blocked:
            return {"verdict": "NOT_RUN", **identifiers,
                    "reason": blocked, "checks": []}

        paths = {file["path"] for file in files}
        results = []
        with TemporaryDirectory(prefix="lab-feature-integration-") as directory:
            for name, owners, entrypoints, mapping in self.checks:
                check_stop()
                row = {"name": name, "owners": owners}
                missing = sorted(entrypoints - paths)
                if missing:
                    row.update(status="FAIL", reason="Missing entrypoints: " + ", ".join(missing))
                else:
                    try:
                        status, invocations = qa_verify._run_check(
                            mapping, {"files": files}, Path(directory), check_stop)
                        # The random scratch path is not an observation; keep identical
                        # candidates' evidence identical so a resumed repair is recognized.
                        for item in invocations:
                            for stream in ("stdout", "stderr"):
                                for prefix in (str(Path(directory).resolve()), directory):
                                    item[stream] = item[stream].replace(prefix, "<candidate>")
                        row.update(status=status, invocations=invocations)
                    except OSError as exc:
                        row.update(status="NOT_RUN", reason=f"Could not run check: {exc}")
                results.append(row)
        statuses = {row["status"] for row in results}
        verdict = "NOT_RUN" if "NOT_RUN" in statuses else "CHANGES_REQUIRED" if "FAIL" in statuses else "PASS"
        return {"verdict": verdict, **identifiers, "checks": results}
