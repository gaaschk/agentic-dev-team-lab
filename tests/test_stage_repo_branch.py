from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from team_agents.repo_input import RepoInputError
from team_agents.stage_repo_branch import BranchStageError, stage_local_branch

GIT = shutil.which("git")


@unittest.skipUnless(GIT, "Git not available")
class StageBranchTests(unittest.TestCase):
    def fixture(self, root, content=b"before\n"):
        source = root / "public-fixture"
        source.mkdir()

        def command(*args):
            return subprocess.check_output([GIT, "-C", str(source), "-c", "core.hooksPath=/dev/null",
                                            *args], stderr=subprocess.DEVNULL).decode().strip()

        command("init", "--template=")
        (source / "note.txt").write_bytes(content)
        command("add", "--", "note.txt")
        command("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit",
                "--no-gpg-sign", "-m", "base")
        return source, command("rev-parse", "HEAD")

    def test_review_branch_has_exact_base_and_no_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, base = self.fixture(root)
            snapshot = {"repository": "example/project", "commit": base, "issue_number": 42,
                        "files": [{"path": "note.txt", "content": "before\n"}]}

            def fixture_fetch(repo, env, url, commit):
                self.assertEqual(url, "https://github.com/example/project")
                self.assertEqual(commit, base)
                subprocess.run([GIT, "-C", str(repo), "-c", "protocol.file.allow=always",
                                "fetch", "--no-tags", str(source), commit], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

            with patch("team_agents.stage_repo_branch._fetch", side_effect=fixture_fetch):
                result = stage_local_branch(snapshot, [{"path": "note.txt", "content": "after\n"}],
                                            str(uuid4()), parent=root)
                mismatched = {**snapshot, "files": [{"path": "note.txt", "content": "wrong base\n"}]}
                with self.assertRaisesRegex(BranchStageError, "recorded base"):
                    stage_local_branch(mismatched, [{"path": "note.txt", "content": "after\n"}],
                                       str(uuid4()), parent=root)
            self.assertFalse(result["published"])
            self.assertEqual(result["issue_number"], 42)
            self.assertEqual((source / "note.txt").read_text(), "before\n")
            repo = Path(result["path"])
            self.assertFalse((repo / "note.txt").exists())
            self.assertEqual(subprocess.check_output([GIT, "-C", str(repo), "remote"]), b"")
            self.assertEqual(subprocess.check_output([GIT, "-C", str(repo), "rev-parse", "HEAD^"])
                             .decode().strip(), base)
            self.assertEqual(subprocess.check_output([GIT, "-C", str(repo), "show", "HEAD:note.txt"]),
                             b"after\n")

    def test_preserves_mixed_line_endings_and_unicode_in_the_staged_blob(self):
        before = "one\r\ntwo\rhere\u2028next\nlast"
        after = "one\r\nrevised\rhere\u2028next\nlast"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, base = self.fixture(root, before.encode("utf-8"))
            snapshot = {"repository": "example/project", "commit": base,
                        "files": [{"path": "note.txt", "content": before}]}

            def fixture_fetch(repo, env, url, commit):
                subprocess.run([GIT, "-C", str(repo), "-c", "protocol.file.allow=always",
                                "fetch", "--no-tags", str(source), commit], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

            with patch("team_agents.stage_repo_branch._fetch", side_effect=fixture_fetch):
                result = stage_local_branch(snapshot, [{"path": "note.txt", "content": after}],
                                            str(uuid4()), parent=root)
            self.assertEqual(subprocess.check_output([GIT, "-C", result["path"], "show", "HEAD:note.txt"]),
                             after.encode("utf-8"))

    def test_rejects_outside_revision_before_fetch(self):
        snapshot = {"repository": "example/project", "commit": "a" * 40,
                    "files": [{"path": "note.txt", "content": "before\n"}]}
        with patch("team_agents.stage_repo_branch._fetch") as fetch:
            with self.assertRaises(RepoInputError):
                stage_local_branch(snapshot, [{"path": ".git/config", "content": "not allowed"}], str(uuid4()))
            fetch.assert_not_called()

