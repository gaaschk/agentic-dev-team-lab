import base64
import hashlib
import unittest
from unittest.mock import Mock

from team_agents.repo_input import RepoInputError, draft_patch, load_public_snapshot


class RepoInputTests(unittest.TestCase):
    repo = "https://github.com/example/project"
    sha = "a" * 40
    tree = "b" * 40

    def fixture(self, raw=b"original\n", mode="100644"):
        sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        return [
            {"sha": self.sha, "tree": {"sha": self.tree}},
            {"sha": self.tree, "truncated": False, "tree": [
                {"sha": sha, "mode": mode, "size": len(raw), "type": "blob", "path": "src/app.py"}]},
            {"sha": sha, "encoding": "base64", "content": base64.b64encode(raw).decode()},
        ]

    def test_only_pinned_regular_verified_files_enter_patch(self):
        get = Mock(side_effect=self.fixture())
        result = load_public_snapshot(self.repo, self.sha, ["src/app.py"], get=get)
        self.assertEqual(result["commit"], self.sha)
        self.assertTrue(get.call_args_list[0].args[0].endswith(self.sha))
        self.assertEqual(result["files"], [{"path": "src/app.py", "content": "original\n"}])
        self.assertIn("-original\n+new\n", draft_patch(result, [{"path": "src/app.py", "content": "new\n"}]))
        with self.assertRaisesRegex(RepoInputError, "explicitly selected"):
            draft_patch(result, [{"path": "other.py", "content": "not authorized"}])

    def test_rejects_redirect_target_shape_traversal_symlink_and_wrong_blob(self):
        get = Mock()
        for url, sha, path in (("https://github.com@example.test/x/y", self.sha, "src/app.py"),
                               (self.repo, "main", "src/app.py"),
                               (self.repo, self.sha, "../outside"),
                               (self.repo, self.sha, ".github/workflows/publish.yml")):
            with self.assertRaises(RepoInputError):
                load_public_snapshot(url, sha, [path], get=get)
        get.assert_not_called()
        symlink = Mock(side_effect=self.fixture(mode="120000"))
        with self.assertRaisesRegex(RepoInputError, "regular file"):
            load_public_snapshot(self.repo, self.sha, ["src/app.py"], get=symlink)
        self.assertEqual(symlink.call_count, 2)
        bad = self.fixture()
        bad[-1]["content"] = base64.b64encode(b"wrong file").decode()
        with self.assertRaisesRegex(RepoInputError, "verified UTF-8"):
            load_public_snapshot(self.repo, self.sha, ["src/app.py"], get=Mock(side_effect=bad))

    def test_patch_preserves_missing_newline_marker(self):
        snapshot = {"files": [{"path": "note.txt", "content": "before"}]}
        patch = draft_patch(snapshot, [{"path": "note.txt", "content": "after\n"}])
        self.assertIn("-before\n\\ No newline at end of file\n+after\n", patch)

