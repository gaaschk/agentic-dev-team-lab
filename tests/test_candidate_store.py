import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from team_agents.candidate_store import CandidateStore, candidate_digest


class CandidateStoreTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "retained"
        self.store = CandidateStore(self.root)
        self.run_id = str(uuid4())
        self.files = [{"path": "main.py", "content": "print('hello')\n"}]
        self.evidence = {"verdict": "PASS", "candidate_digest": candidate_digest(self.files),
                         "checks": [{"criterion_id": 1, "status": "PASS"}]}

    def test_digest_stable_under_order_and_sensitive_to_path_or_content(self):
        other = {"path": "docs/readme.md", "content": "Hello"}
        self.assertEqual(candidate_digest(self.files + [other]),
                         candidate_digest([other] + self.files))
        for replacement in ({"path": "other.py", "content": self.files[0]["content"]},
                            {"path": "main.py", "content": "print('changed')"}):
            self.assertNotEqual(candidate_digest(self.files), candidate_digest([replacement]))
        self.assertEqual(len(candidate_digest([])), 64)

    def test_restart_retains_candidate_and_traceable_evidence(self):
        saved = self.store.save(self.run_id, self.files, self.evidence)
        self.files[0]["content"] = "changed by caller"
        self.evidence["checks"].clear()
        loaded = CandidateStore(self.root).load(self.run_id)
        self.assertEqual(saved, loaded)
        self.assertEqual(loaded["evidence"]["checks"][0]["criterion_id"], 1)
        self.assertEqual(loaded["candidate_digest"], candidate_digest(loaded["files"]))

    def test_record_immutable_even_using_other_uuid_spelling(self):
        saved = self.store.save(self.run_id, self.files, self.evidence)
        with self.assertRaises(FileExistsError):
            self.store.save(self.run_id.replace("-", ""), self.files, {"verdict": "NOT_RUN"})
        self.assertEqual(self.store.load(self.run_id), saved)
        self.assertEqual(list(self.root.glob(".candidate-*")), [])

    def test_missing_record_does_not_create_directory(self):
        self.assertIsNone(self.store.load(self.run_id))
        self.assertFalse(self.root.exists())

    def test_mismatched_or_missing_digest_cannot_pass(self):
        for evidence in ({"verdict": "PASS"}, {"verdict": "PASS", "candidate_digest": "wrong"}):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                self.store.save(self.run_id, self.files, evidence)
        self.assertFalse(self.root.exists())

    def test_unrun_draft_can_be_retained_without_claiming_pass(self):
        result = self.store.save(self.run_id, self.files, {"verdict": "NOT_RUN"})
        self.assertEqual(result["evidence"]["verdict"], "NOT_RUN")

    def test_tampered_files_or_evidence_or_digest_are_rejected(self):
        self.store.save(self.run_id, self.files, self.evidence)
        path = next(self.root.glob("*.json"))
        original = path.read_text()
        for field, value in (("files", [{"path": "main.py", "content": "altered"}]),
                             ("evidence", {"verdict": "NOT_RUN"}),
                             ("candidate_digest", "0" * 64)):
            data = json.loads(original)
            data["record"][field] = value
            path.write_text(json.dumps(data))
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.store.load(self.run_id)

    def test_partial_or_failed_publication_never_becomes_a_record(self):
        with patch("team_agents.candidate_store.os.link", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.store.save(self.run_id, self.files, self.evidence)
        self.assertIsNone(self.store.load(self.run_id))
        self.assertEqual(list(self.root.iterdir()), [])
        # A leftover interrupted staging file is never a downloadable record.
        (self.root / ".candidate-interrupted").write_text('{"unfinished":')
        self.assertIsNone(CandidateStore(self.root).load(self.run_id))

    def test_rejects_unsafe_nonportable_and_colliding_paths(self):
        for path in ("../x", "/x", "a/../x", "a//x", "a/./x", "a\\x", "C:/x", "NUL.txt",
                     "a/CON", "a.", "a ", "a/", "a\x00b", "a:b", "a?b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                candidate_digest([{"path": path, "content": "x"}])
        for paths in (("a", "a"), ("A.py", "a.py"), ("é", "e\u0301"), ("a", "a/b")):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                candidate_digest([{"path": path, "content": "x"} for path in paths])

    def test_rejects_invalid_ids_size_text_and_empty_candidate(self):
        for run_id in ("../escape", "", None, "not-a-uuid", "{" + self.run_id + "}"):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                self.store.load(run_id)
        with self.assertRaises(ValueError):
            candidate_digest([{"path": "x", "content": "x" * (10 * 1024 * 1024)}])
        with self.assertRaises(ValueError):
            candidate_digest([{"path": "x", "content": "\ud800"}])
        with self.assertRaises(ValueError):
            self.store.save(self.run_id, [], {"verdict": "NOT_RUN"})

    def test_symlink_records_and_replaced_store_are_rejected(self):
        self.root.mkdir()
        outside = Path(self.temp.name) / "outside.json"
        outside.write_text("{}")
        path = self.root / (self.run_id.replace("-", "") + ".json")
        path.symlink_to(outside)
        for action in (lambda: self.store.load(self.run_id),
                       lambda: self.store.save(self.run_id, self.files, self.evidence)):
            with self.assertRaises(ValueError):
                action()
        path.unlink()
        self.root.rmdir()
        self.root.symlink_to(Path(self.temp.name), target_is_directory=True)
        with self.assertRaises(ValueError):
            self.store.save(self.run_id, self.files, self.evidence)
        with self.assertRaises(ValueError):
            CandidateStore(self.root)

    def test_malformed_record_is_reported_as_invalid(self):
        self.store.save(self.run_id, self.files, self.evidence)
        path = next(self.root.glob("*.json"))
        for contents in ('{"record":', "null", "[]", '{"version": 2}'):
            path.write_text(contents)
            with self.subTest(contents=contents), self.assertRaises(ValueError):
                self.store.load(self.run_id)
