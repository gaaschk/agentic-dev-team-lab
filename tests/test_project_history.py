import tempfile
from pathlib import Path
from unittest import TestCase

from team_agents.project_history import DEFAULT_PATH, ProjectHistory


class ProjectHistoryTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "history.sqlite3"

    def test_default_store_is_in_ignored_agents_folder(self):
        self.assertEqual(DEFAULT_PATH.parent.name, ".agents")

    def test_run_survives_a_fresh_instance(self):
        brief = "Build a notes app.\n'; DROP TABLE runs; --"
        run_id = ProjectHistory(self.path).start(brief, "/tmp/out", autonomous=True)
        ProjectHistory(self.path).update(run_id, "running")
        ProjectHistory(self.path).update(run_id, "completed", run_path="/tmp/out/run-1")
        run = ProjectHistory(self.path).get(run_id)
        self.assertEqual(run["brief"], brief)
        self.assertEqual(run["output_root"], "/tmp/out")
        self.assertIs(run["autonomous"], True)
        self.assertIs(run["auto_retry"], False)
        self.assertEqual((run["status"], run["run_path"]), ("completed", "/tmp/out/run-1"))
        self.assertIsNone(run["parent_id"])

    def test_retry_is_a_new_run_linked_to_the_original(self):
        history = ProjectHistory(self.path)
        first = history.start("Brief", "/tmp/out", auto_retry=True)
        history.update(first, "failed", run_path="/tmp/out/run-1")
        second = ProjectHistory(self.path).retry(first)
        self.assertNotEqual(first, second)
        old, new = history.get(first), history.get(second)
        self.assertEqual((old["status"], old["run_path"]), ("failed", "/tmp/out/run-1"))
        self.assertEqual(new["parent_id"], first)
        self.assertEqual((new["status"], new["run_path"]), ("started", None))
        self.assertEqual((new["brief"], new["output_root"], new["auto_retry"]),
                         ("Brief", "/tmp/out", True))
        self.assertEqual([r["id"] for r in history.recent()], [second, first])

    def test_recent_is_newest_first_and_limited(self):
        history = ProjectHistory(self.path)
        ids = [history.start(f"Brief {i}", "/tmp/out") for i in range(3)]
        self.assertEqual([r["id"] for r in history.recent()], ids[::-1])
        self.assertEqual([r["id"] for r in history.recent(limit=1)], [ids[-1]])

    def test_rejects_unknown_ids_and_statuses(self):
        history = ProjectHistory(self.path)
        run_id = history.start("Brief", "/tmp/out")
        self.assertIsNone(history.get("missing"))
        with self.assertRaises(ValueError):
            history.update(run_id, "approved")
        for call in (lambda: history.update("missing", "running"),
                     lambda: history.retry("missing"),
                     lambda: history.start("Brief", "/tmp/out", parent_id="missing")):
            with self.assertRaises(KeyError):
                call()
        self.assertEqual(history.get(run_id)["status"], "started")
