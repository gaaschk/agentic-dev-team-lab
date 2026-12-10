from pathlib import Path
import tempfile
import unittest

from team_agents.crew_workspace import CrewWorkspaces


class CrewWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        space = CrewWorkspaces(self.root, {"funding": [], "servicing": ["funding"], "unrelated": []})
        self.funding = space.view("funding")
        self.servicing = space.view("servicing")
        self.unrelated = space.view("unrelated")

    def test_workspace_reads_are_scoped_and_same_paths_do_not_mutate_peers(self):
        self.funding.publish([{"path": "ledger.py", "content": "def release():\r\n    return None\r\n"}])
        self.servicing.publish([{"path": "ledger.py", "content": "service ledger"}])
        self.assertEqual(self.funding.read("ledger.py"), "def release():\r\n    return None\r\n")
        self.assertEqual(self.servicing.read("ledger.py"), "service ledger")
        self.assertEqual(self.servicing.search("release", source="funding"), [{"path": "ledger.py", "line": 1}])
        with self.assertRaisesRegex(ValueError, "declared dependencies"):
            self.unrelated.read("ledger.py", source="funding")
        with self.assertRaises(FileNotFoundError):
            self.servicing.read("../funding/ledger.py")

    def test_invalid_or_modified_snapshot_cannot_flow_to_integration(self):
        self.funding.publish([{"path": "ledger.py", "content": "approved"}])
        for path in ("../servicing/ledger.py", "/etc/passwd"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.funding.publish([{"path": path, "content": "invalid"}])
        ledger, = (self.root / "funding").glob("revision-*/ledger.py")
        self.assertEqual(ledger.read_text(), "approved")
        ledger.write_text("changed")
        with self.assertRaisesRegex(ValueError, "differs"):
            self.servicing.files("funding")

