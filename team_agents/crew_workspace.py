"""Disposable host-owned artifact workspaces for Feature Crews.

Crew views can publish their own files and read only declared dependency
snapshots. They are not shell sessions. Integration receives a checked snapshot
rather than a mutable directory used across crews.
"""
from pathlib import Path
import re
import tempfile

from .candidate_store import candidate_digest


class CrewWorkspaces:
    def __init__(self, root, dependencies):
        root = Path(root)
        if not root.is_dir() or root.is_symlink() or any(root.iterdir()):
            raise ValueError("Crew workspace must be a new empty host directory.")
        self._root = root
        self._dependencies = {owner: frozenset(deps) for owner, deps in dependencies.items()}
        self._current = {}
        for owner in self._dependencies:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", owner):
                raise ValueError("Invalid workspace owner.")
            (root / owner).mkdir(mode=0o700)

    def view(self, owner):
        if owner not in self._dependencies:
            raise ValueError("Unknown workspace owner.")
        return CrewView(self, owner)

    def _publish(self, owner, files):
        revision = candidate_digest(files)
        if self._current.get(owner, (None,))[0] == revision:
            return self._read(owner)
        path = Path(tempfile.mkdtemp(prefix="revision-", dir=self._root / owner))
        names = sorted(file["path"] for file in files)
        # Path validation is done by candidate_digest before touching the disk.
        for file in files:
            target = path / file["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(file["content"], encoding="utf-8", newline="")
        self._current[owner] = (revision, path, names)
        return self._read(owner)

    def _read(self, owner):
        revision, path, names = self._current[owner]
        files = [{"path": name, "content": (path / name).read_bytes().decode("utf-8")} for name in names]
        if candidate_digest(files) != revision:
            raise ValueError("Crew workspace snapshot differs from its published revision.")
        return files


class CrewView:
    def __init__(self, workspaces, owner):
        self._workspaces = workspaces
        self._owner = owner

    def publish(self, files):
        return self._workspaces._publish(self._owner, files)

    def files(self, source=None):
        source = self._owner if source is None else source
        if source != self._owner and source not in self._workspaces._dependencies[self._owner]:
            raise ValueError("This crew can read only its own files and declared dependencies.")
        return self._workspaces._read(source)

    def read(self, path, source=None):
        for file in self.files(source):
            if file["path"] == path:
                return file["content"]
        raise FileNotFoundError("The path is not in the published crew snapshot.")

    def search(self, text, source=None):
        """Literal text search returns bounded file/line references."""
        if not isinstance(text, str) or not text or len(text) > 200:
            raise ValueError("Search for 1 to 200 characters of literal text.")
        matches = []
        for file in self.files(source):
            for line_number, line in enumerate(file["content"].splitlines(), 1):
                if text in line:
                    matches.append({"path": file["path"], "line": line_number})
                    if len(matches) == 30:
                        return matches
        return matches

