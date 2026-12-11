import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from team_agents.run_checkpoint import (VERSION, CheckpointError, RunCheckpoint, RunLease, digest,
                                        run_key)


class RunCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "run_checkpoints.sqlite3"
        self.run_id = str(uuid4())

    def tearDown(self):
        self.tmp.cleanup()

    def test_validated_reply_is_keyed_by_run_stage_and_exact_input(self):
        checkpoint = RunCheckpoint(self.path, self.run_id)
        reservation = checkpoint.reserve("draft: design", "a" * 64)
        self.assertIsNone(checkpoint.completed("draft: design", "a" * 64))  # unfinished is not reusable
        checkpoint.complete(reservation, {"interface": "x", "plan": "y"})
        self.assertEqual(checkpoint.completed("draft: design", "a" * 64), {"interface": "x", "plan": "y"})
        self.assertIsNone(checkpoint.completed("draft: design", "b" * 64))
        self.assertIsNone(checkpoint.completed("status: design", "a" * 64))
        self.assertIsNone(RunCheckpoint(self.path, str(uuid4())).completed("draft: design", "a" * 64))
        # Both spellings of one UUID are the same run; anything else is refused.
        self.assertEqual(RunCheckpoint(self.path, run_key(self.run_id)).saved(), 1)
        for bad in ("../x", "1", "", None, self.run_id.upper() + "0"):
            with self.subTest(bad=bad), self.assertRaises(CheckpointError):
                RunCheckpoint(self.path, bad)

    def test_budget_is_reserved_before_calls_and_counts_unfinished_calls(self):
        checkpoint = RunCheckpoint(self.path, self.run_id, limit=2)
        checkpoint.reserve("a", "1" * 64)  # a crash leaves this one unfinished
        resumed = RunCheckpoint(self.path, self.run_id, limit=2)
        resumed.complete(resumed.reserve("b", "2" * 64), {"ok": True})
        with self.assertRaisesRegex(SystemExit, "budget reached"):
            resumed.reserve("c", "3" * 64)
        RunCheckpoint(self.path, str(uuid4()), limit=2).reserve("a", "1" * 64)  # budgets are per run

    def test_only_completed_approval_of_the_same_artifact_is_reused(self):
        checkpoint = RunCheckpoint(self.path, self.run_id)
        backlog = {"epics": [{"title": "Loans"}]}
        self.assertFalse(checkpoint.approved("Approve backlog?", digest(backlog)))
        checkpoint.record_approval("Approve backlog?", digest(backlog))
        self.assertTrue(checkpoint.approved("Approve backlog?", digest(backlog)))
        self.assertFalse(checkpoint.approved("Approve backlog?", digest({"epics": []})))
        self.assertFalse(checkpoint.approved("Approve designs?", digest(backlog)))

    def test_recovery_reuses_exact_replies_but_not_approval_or_repair(self):
        parent = RunCheckpoint(self.path, self.run_id, limit=4)
        child_id = str(uuid4())
        child = RunCheckpoint(self.path, child_id, limit=4)
        key = "a" * 64
        parent.complete(parent.reserve("intake: build", key), {"files": ["kept"]})
        parent.complete(parent.reserve("web: integration repair", key), {"files": ["failed repair"]})
        parent.reserve("funding: unfinished", key)
        parent.record_approval("Approve build?", key)
        parent.record_handoff({"status": "verified"})

        self.assertEqual(parent.seed_recovery(child_id, retry_stage=lambda stage: "repair" in stage), 1)
        self.assertEqual(child.completed("intake: build", key), {"files": ["kept"]})
        self.assertIsNone(child.completed("intake: build", "b" * 64))
        self.assertIsNone(child.completed("web: integration repair", key))
        self.assertFalse(child.approved("Approve build?", key))
        self.assertEqual(child.handoff_events(), [])
        self.assertEqual(parent.completed("web: integration repair", key), {"files": ["failed repair"]})
        self.assertTrue(parent.approved("Approve build?", key))
        self.assertEqual(parent.handoff_events(), [{"status": "verified"}])
        child.complete(child.reserve("web: integration repair", key), {"files": ["revised"]})
        with self.assertRaisesRegex(SystemExit, "budget reached"):
            child.reserve("extra", key)
        self.assertEqual(child.saved(), 2)
        with self.assertRaisesRegex(CheckpointError, "already has"):
            parent.seed_recovery(child_id, retry_stage=lambda _: False)

    def test_sibling_recoveries_each_have_the_original_remaining_budget(self):
        parent = RunCheckpoint(self.path, self.run_id, limit=2)
        key = "a" * 64
        parent.complete(parent.reserve("build", key), {"files": ["one"]})
        for _ in range(2):
            child_id = str(uuid4())
            self.assertEqual(parent.seed_recovery(child_id, retry_stage=lambda _: False), 1)
            child = RunCheckpoint(self.path, child_id, limit=2)
            self.assertEqual(child.completed("build", key), {"files": ["one"]})
            child.complete(child.reserve("repair", key), {"files": ["two"]})
            with self.assertRaisesRegex(SystemExit, "budget reached"):
                child.reserve("extra", key)
        self.assertTrue(parent.has_budget())
        self.assertEqual(parent.saved(), 1)

    def test_recovery_refuses_corrupt_checkpoint_even_for_excluded_reply(self):
        parent = RunCheckpoint(self.path, self.run_id)
        key = "a" * 64
        child_id = str(uuid4())
        parent.complete(parent.reserve("build", key), {"files": ["one"]})
        parent.complete(parent.reserve("repair", key), {"files": ["two"]})
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE crew_calls SET result = '{}' WHERE stage = 'repair'")
        with self.assertRaisesRegex(CheckpointError, "integrity"):
            parent.seed_recovery(child_id, retry_stage=lambda stage: stage == "repair")
        self.assertEqual(RunCheckpoint(self.path, child_id).saved(), 0)

    def test_recovery_refuses_exhausted_budget_and_same_id(self):
        parent = RunCheckpoint(self.path, self.run_id, limit=1)
        parent.complete(parent.reserve("build", "a" * 64), {"files": ["one"]})
        with self.assertRaisesRegex(CheckpointError, "budget remaining"):
            parent.seed_recovery(str(uuid4()), retry_stage=lambda _: False)
        with self.assertRaisesRegex(CheckpointError, "separate"):
            parent.seed_recovery(self.run_id, retry_stage=lambda _: False)

    def test_tampered_reply_or_unknown_version_is_refused(self):
        checkpoint = RunCheckpoint(self.path, self.run_id)
        checkpoint.complete(checkpoint.reserve("draft: design", "a" * 64), {"plan": "kept"})
        self.assertEqual(checkpoint.verify(), 1)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE crew_calls SET result = '{\"plan\":\"forged\"}'")
        with self.assertRaisesRegex(CheckpointError, "integrity"):
            checkpoint.verify()
        with self.assertRaisesRegex(CheckpointError, "integrity"):
            checkpoint.completed("draft: design", "a" * 64)
        with sqlite3.connect(self.path) as db:
            db.execute(f"PRAGMA user_version = {VERSION + 1}")
        with self.assertRaisesRegex(CheckpointError, "version"):
            checkpoint.saved()

    def test_optional_handoff_table_checks_integrity_without_changing_legacy_replies(self):
        checkpoint = RunCheckpoint(self.path, self.run_id)
        key = "a" * 64
        checkpoint.complete(checkpoint.reserve("design", key), {"plan": "keep"})
        self.assertEqual(checkpoint.handoff_events(), [])
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master"
                                         " WHERE name = 'crew_handoff_events'").fetchone())
        event = {"status": "open"}
        self.assertTrue(checkpoint.record_handoff(event))
        self.assertFalse(checkpoint.record_handoff(event))
        self.assertEqual(checkpoint.handoff_events(), [event])
        self.assertEqual(checkpoint.completed("design", key), {"plan": "keep"})
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (VERSION,))
            db.execute("UPDATE crew_handoff_events SET event = ?", ('{"status":"verified"}',))
        with self.assertRaisesRegex(CheckpointError, "integrity"):
            checkpoint.handoff_events()

    def test_non_database_file_is_refused_not_overwritten(self):
        self.path.write_bytes(b"not a database" * 100)
        with self.assertRaises(CheckpointError):
            RunCheckpoint(self.path, self.run_id).verify()
        self.assertEqual(self.path.read_bytes(), b"not a database" * 100)

    def test_missing_store_is_empty_and_not_created_by_reads(self):
        checkpoint = RunCheckpoint(self.path, self.run_id)
        self.assertEqual((checkpoint.saved(), checkpoint.verify()), (0, 0))
        self.assertFalse(self.path.exists())

    def test_symlinked_store_is_refused(self):
        target = Path(self.tmp.name) / "elsewhere.sqlite3"
        os.symlink(target, self.path)
        with self.assertRaises(CheckpointError):
            RunCheckpoint(self.path, self.run_id).reserve("a", "1" * 64)
        self.assertFalse(target.exists())


class RunLeaseTests(unittest.TestCase):
    def test_one_holder_per_run_and_release_frees_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_id = str(uuid4())
            first, second = RunLease(tmp, run_id), RunLease(tmp, run_id)
            self.assertFalse(first.held_elsewhere())
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            self.assertTrue(second.held_elsewhere())
            self.assertTrue(RunLease(tmp, str(uuid4())).acquire())  # other runs are unaffected
            first.release()
            self.assertTrue(second.acquire())
            second.release()


if __name__ == "__main__":
    unittest.main()
