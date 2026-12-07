"""Host-owned, immutable candidate records. Never put this store in an agent workspace."""

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import unicodedata
from uuid import UUID

MAX_BYTES = 10 * 1024 * 1024
MAX_RECORD_BYTES = 80 * 1024 * 1024  # JSON escaping may enlarge source text.
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValueError("Candidate record must contain valid JSON and UTF-8 text.") from exc


def _files(files):
    if not isinstance(files, (list, tuple)):
        raise ValueError("Candidate files must be a list.")
    result, paths, size = [], set(), 0
    for file in files:
        if (not isinstance(file, dict) or set(file) != {"path", "content"}
                or not isinstance(file["path"], str) or not isinstance(file["content"], str)):
            raise ValueError("Candidate files need a path and text content.")
        path, content = file["path"], file["content"]
        parts = path.split("/")
        if (not path or any(not p or p in (".", "..") or p.endswith((" ", "."))
                            or _DEVICE.match(p)
                            or any(ord(c) < 32 or c in '<>:"|?*\\' for c in p) for p in parts)):
            raise ValueError("Candidate contains an unsafe or nonportable path.")
        key = tuple(unicodedata.normalize("NFC", p).casefold() for p in parts)
        if any(key[:len(old)] == old or old[:len(key)] == key for old in paths):
            raise ValueError("Candidate contains duplicate or overlapping paths.")
        paths.add(key)
        try:
            size += len(path.encode("utf-8")) + len(content.encode("utf-8"))
        except UnicodeError as exc:
            raise ValueError("Candidate contains invalid UTF-8 text.") from exc
        if size > MAX_BYTES:
            raise ValueError("Candidate exceeds the 10 MiB limit.")
        result.append({"path": path, "content": content})
    return sorted(result, key=lambda file: file["path"])


def candidate_digest(files):
    """SHA-256 of canonical paths and UTF-8 contents, independent of input order."""
    return hashlib.sha256(_json(_files(files))).hexdigest()


def _record(files, evidence):
    files = _files(files)
    if not files:
        raise ValueError("Cannot retain an empty candidate.")
    digest = candidate_digest(files)
    if not isinstance(evidence, dict):
        raise ValueError("Verification evidence must be an object.")
    if len(_json(evidence)) > MAX_BYTES:
        raise ValueError("Verification evidence exceeds the 10 MiB limit.")
    if evidence.get("verdict") == "PASS" and evidence.get("candidate_digest") != digest:
        raise ValueError("Passing evidence does not match this candidate.")
    # Detach evidence from mutable caller objects as well as checking JSON compatibility.
    return {"files": files, "candidate_digest": digest,
            "evidence": json.loads(_json(evidence))}


class CandidateStore:
    """Each run gets one atomically published record; existing records never change."""

    def __init__(self, root):
        root = Path(root).absolute()
        if root.is_symlink():
            raise ValueError("Candidate store must not be a symlink.")
        # Resolve trusted host configuration once (including macOS's /var alias).
        # Subsequent replacements of this directory or its ancestors are refused.
        self.root = root.resolve()

    def _path(self, run_id, *, create=False):
        if not isinstance(run_id, str):
            raise ValueError("Invalid run ID.")
        try:
            parsed = UUID(run_id)
        except ValueError as exc:
            raise ValueError("Invalid run ID.") from exc
        if run_id not in (parsed.hex, str(parsed)):
            raise ValueError("Invalid run ID.")
        # Refuse symlinked ancestors too: the host store must not resolve into agent files.
        for parent in (self.root, *self.root.parents):
            if parent.is_symlink():
                raise ValueError("Candidate store must not use symlinks.")
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        return self.root / (parsed.hex + ".json")

    def save(self, run_id, files, evidence):
        record = _record(files, evidence)
        path = self._path(run_id, create=True)
        if path.is_symlink():
            raise ValueError("Candidate record must not be a symlink.")
        payload = _json({"version": 1, "record": record,
                         "record_digest": hashlib.sha256(_json(record)).hexdigest()})
        fd, temporary = tempfile.mkstemp(prefix=".candidate-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            # Hard-link publication is atomic and fails if another writer won the run ID.
            os.link(temporary, path)
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            os.unlink(temporary)
        return record

    def load(self, run_id):
        path = self._path(run_id)
        if path.is_symlink():
            raise ValueError("Candidate record must not be a symlink.")
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(MAX_RECORD_BYTES + 1)
        if len(data) > MAX_RECORD_BYTES:
            raise ValueError("Candidate record is too large.")
        try:
            envelope = json.loads(data)
            if (set(envelope) != {"version", "record", "record_digest"}
                    or envelope["version"] != 1):
                raise ValueError("Unknown candidate record format.")
            record = envelope["record"]
            if (not isinstance(record, dict)
                    or set(record) != {"files", "candidate_digest", "evidence"}
                    or hashlib.sha256(_json(record)).hexdigest() != envelope["record_digest"]):
                raise ValueError("Candidate record integrity check failed.")
            checked = _record(record["files"], record["evidence"])
            if checked != record:
                raise ValueError("Candidate record does not match its digest.")
            return checked
        except (TypeError, KeyError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid candidate record.") from exc
