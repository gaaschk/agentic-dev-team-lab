"""Read-only public GitHub inputs pinned to an exact commit.

Only explicitly selected UTF-8 regular blobs are loaded. Repository text is
untrusted source material; nothing is cloned, imported, executed or pushed.
"""
import base64
import binascii
from difflib import unified_diff
import hashlib
import json
from pathlib import PurePosixPath
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

API = "https://api.github.com"
SELECTED_MAX = 8
MAX_BLOB = 32 * 1024
MAX_TOTAL = 128 * 1024
MAX_METADATA = 2 * 1024 * 1024
_REPO = re.compile(r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9_.-]{1,100})/?\Z")
_OID = re.compile(r"[0-9a-f]{40}\Z")
_PATH = re.compile(r"[A-Za-z0-9_./-]{1,240}\Z")


class RepoInputError(ValueError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _get(path, maximum):
    request = Request(API + path, headers={"Accept": "application/vnd.github+json",
                   "User-Agent": "agentic-dev-team-lab", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=10) as response:
            raw = response.read(maximum + 1)
    except (OSError, HTTPError, URLError) as exc:
        raise RepoInputError("Could not fetch this public GitHub revision or file.") from exc
    if len(raw) > maximum:
        raise RepoInputError("GitHub result exceeds the public input size limit.")
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise RepoInputError("GitHub returned unreadable metadata.") from exc
    if not isinstance(result, dict):
        raise RepoInputError("GitHub returned an unexpected response.")
    return result


def _safe_path(path):
    if not isinstance(path, str) or not _PATH.fullmatch(path):
        return False
    parts = path.split("/")
    return (all(part and part not in (".", "..") and not part.endswith(".") for part in parts)
            and not any(part.casefold() in {".git", ".github", ".agents", ".ssh"} for part in parts)
            and not any(part.casefold().startswith(".env") for part in parts)
            and PurePosixPath(path).as_posix() == path)


def _oid(value):
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise RepoInputError("Use a full 40-character Git commit SHA.")
    return value


def load_public_snapshot(url, commit, paths, *, get=_get):
    match = _REPO.fullmatch(url) if isinstance(url, str) else None
    if not match or match[2] in (".", "..") or match[2].endswith(".git"):
        raise RepoInputError("Use a public repository URL: https://github.com/owner/repository.")
    if not isinstance(paths, (list, tuple)) or not 1 <= len(paths) <= SELECTED_MAX:
        raise RepoInputError(f"Choose 1 to {SELECTED_MAX} text file paths.")
    if any(not _safe_path(path) for path in paths) or len({path.casefold() for path in paths}) != len(paths):
        raise RepoInputError("Choose distinct repository text files, excluding protected paths.")
    commit = _oid(commit)
    repository = "/".join(match.groups())
    prefix = "/repos/" + repository
    metadata = get(prefix + "/git/commits/" + commit, MAX_METADATA)
    if metadata.get("sha") != commit or not isinstance(metadata.get("tree"), dict):
        raise RepoInputError("GitHub did not return the exact pinned commit.")
    tree_id = _oid(metadata["tree"].get("sha"))
    tree = get(prefix + "/git/trees/" + tree_id + "?recursive=1", MAX_METADATA)
    if (tree.get("sha") != tree_id or tree.get("truncated") is not False
            or not isinstance(tree.get("tree"), list)):
        raise RepoInputError("Could not verify a complete tree at the pinned commit.")
    selected = {item.get("path"): item for item in tree["tree"] if isinstance(item, dict)
                and isinstance(item.get("path"), str) and item["path"] in paths}
    files = []
    total_bytes = 0
    for path in sorted(paths):
        item = selected.get(path, {})
        if item.get("type") != "blob" or item.get("mode") not in {"100644", "100755"}:
            raise RepoInputError(f"{path} is not a regular file at the pinned commit.")
        size = item.get("size")
        if type(size) is not int or not 0 <= size <= MAX_BLOB or total_bytes + size > MAX_TOTAL:
            raise RepoInputError(f"{path} exceeds the source snapshot size limit.")
        expected = _oid(item.get("sha"))
        blob = get(prefix + "/git/blobs/" + expected, MAX_BLOB * 2)
        try:
            if blob.get("sha") != expected or blob.get("encoding") != "base64":
                raise ValueError()
            raw = base64.b64decode("".join(blob["content"].split()), validate=True)
            actual = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
            if len(raw) != size or actual != expected or b"\0" in raw:
                raise ValueError()
            text = raw.decode("utf-8")
        except (ValueError, TypeError, KeyError, AttributeError, binascii.Error) as exc:
            raise RepoInputError(f"{path} is not a verified UTF-8 source file.") from exc
        files.append({"path": path, "content": text})
        total_bytes += size
    return {"repository": repository, "commit": commit, "files": files}


def _git_lines(text):
    # Git delimits lines on LF, not on Python's additional Unicode line breaks.
    *complete, tail = text.split("\n")
    return [line + "\n" for line in complete] + ([tail] if tail else [])


def draft_patch(snapshot, revisions):
    """Make a textual proposal; no worktree writes or claims that QA ran."""
    original = {file["path"]: file["content"] for file in snapshot["files"]}
    seen = set()
    changes = []
    for file in sorted(revisions, key=lambda f: f["path"]):
        name, revised = file["path"], file["content"]
        if name not in original or name in seen or not isinstance(revised, str) or "\0" in revised:
            raise RepoInputError("Patch can update only explicitly selected text files, once each.")
        seen.add(name)
        if len(revised.encode("utf-8")) > MAX_BLOB:
            raise RepoInputError("A revised file is too large.")
        for line in unified_diff(_git_lines(original[name]), _git_lines(revised),
                                 "a/" + name, "b/" + name):
            changes.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(changes)

