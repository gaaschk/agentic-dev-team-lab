"""Prepare a real local Git review branch from a retained public-project draft.

The output is a private bare repo with one review branch. No repository files
are checked out or executed, and no remote is configured for writes.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .candidate_store import CandidateStore
from .project_history import DEFAULT_PATH, ProjectHistory
from .repo_input import _REPO, _oid, draft_patch
from .run_checkpoint import run_key


class BranchStageError(ValueError):
    pass


def _git(repo, env, *args, data=None):
    try:
        result = subprocess.run(
            [shutil.which("git") or "/usr/bin/git", "-C", str(repo), "-c", "protocol.file.allow=never",
             "-c", "core.hooksPath=/dev/null", "-c", "http.followRedirects=false",
             "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false", *args],
            env=env, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=75)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BranchStageError("Could not complete local Git staging.") from exc
    if result.returncode:
        raise BranchStageError(f"Git could not complete {args[0]}; no remote was changed.")
    return result.stdout


def _fetch(repo, env, source, commit):
    _git(repo, env, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", source, commit)


def stage_local_branch(snapshot, revisions, run_id, *, parent=None):
    key = run_key(run_id)
    commit = _oid(snapshot["commit"])
    repository = snapshot["repository"]
    source = "https://github.com/" + repository
    match = _REPO.fullmatch(source)
    if not match or match[2] in (".", "..") or match[2].endswith(".git"):
        raise BranchStageError("Only the recorded public GitHub repository can be staged.")
    patch = draft_patch(snapshot, revisions)
    if not patch:
        raise BranchStageError("The saved candidate contains no patch.")
    modified = {f["path"] for f in revisions if any(f["path"] == old["path"] and f["content"] != old["content"]
                                                   for old in snapshot["files"])}
    root = Path(tempfile.mkdtemp(prefix="dev-team-review-", dir=parent))
    repo = root / "review.git"
    home = root / "home"
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home), "PATH": os.defpath,
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "Agentic Dev Team", "GIT_AUTHOR_EMAIL": "dev-team@example.invalid",
           "GIT_COMMITTER_NAME": "Agentic Dev Team", "GIT_COMMITTER_EMAIL": "dev-team@example.invalid"}
    branch = "dev-team/review-" + key[:12]
    try:
        repo.mkdir(mode=0o700)
        home.mkdir(mode=0o700)
        _git(repo, env, "init", "--bare", "--template=")
        _fetch(repo, env, source, commit)
        if _git(repo, env, "rev-parse", "FETCH_HEAD").decode().strip() != commit:
            raise BranchStageError("Fetched revision does not match the recorded base.")
        for entry in snapshot["files"]:
            old = _git(repo, env, "show", commit + ":" + entry["path"])
            if old != entry["content"].encode("utf-8"):
                raise BranchStageError("Fetched file does not match the recorded base.")
        _git(repo, env, "read-tree", commit)
        data = patch.encode("utf-8")
        _git(repo, env, "apply", "--check", "--cached", "-", data=data)
        _git(repo, env, "apply", "--cached", "-", data=data)
        paths = _git(repo, env, "diff", "--cached", "--name-only", "-z", commit).decode("utf-8")
        if set(paths.rstrip("\0").split("\0")) != modified:
            raise BranchStageError("The Git patch unexpectedly changed paths outside the draft.")
        tree = _oid(_git(repo, env, "write-tree").decode().strip())
        staged = _oid(_git(repo, env, "commit-tree", tree, "-p", commit, "-m",
                           "Draft from recorded Dev Team project").decode().strip())
        revised = {entry["path"]: entry["content"] for entry in revisions}
        for path in modified:
            if _git(repo, env, "show", staged + ":" + path) != revised[path].encode("utf-8"):
                raise BranchStageError("The review branch does not match the exact saved draft.")
        _git(repo, env, "update-ref", "refs/heads/" + branch, staged)
        _git(repo, env, "symbolic-ref", "HEAD", "refs/heads/" + branch)
        if _git(repo, env, "rev-parse", "HEAD^").decode().strip() != commit:
            raise BranchStageError("The review branch does not have the saved base as its parent.")
        return {"path": str(repo), "branch": branch, "commit": staged, "base": commit,
                "repository": source, "issue_number": snapshot.get("issue_number"), "published": False}
    except BaseException:
        shutil.rmtree(root)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--history", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--parent", type=Path, help="Optional directory to hold the isolated review repo")
    args = parser.parse_args()
    try:
        run_key(args.run_id)
        snapshot = ProjectHistory(args.history).repo_input(args.run_id)
        candidate = CandidateStore(args.history.parent / "candidates").load(args.run_id) if snapshot else None
        if not candidate:
            raise BranchStageError("No retained public repository draft for this run.")
        result = stage_local_branch(snapshot, candidate["files"], args.run_id, parent=args.parent)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Local branch staging failed: {exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

