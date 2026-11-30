import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from examples.reading_list import asdlc_pilot as pilot
from examples.reading_list.qa_reading_list import QAFailure
from team_agents import sandbox

STORE = """import json
import os
from pathlib import Path
path = Path(os.environ["READINGLIST_FILE"])
def load():
    return json.loads(path.read_text()) if path.exists() else []
def save(books):
    path.write_text(json.dumps(books))
"""

BASE = """from store import load, save
books = load()
while True:
    action = input("1 add, 2 list, 3 quit: ")
    if action == "1":
        books.append({"title": input("Title: "), "author": input("Author: ")})
        save(books)
        print("Book added.")
    elif action == "2":
        for i, book in enumerate(books, 1):
            print(f"{i}. {book['title']} — {book['author']}")
    elif action == "3":
        break
"""

SEARCH = """    elif action == "4":
        query = input("Search: ").casefold()
        matches = [book for book in books if any(query in x.casefold() for x in book.values())]
        for book in matches:
            print(f"{book['title']} — {book['author']}")
        if not matches:
            print("No matching books.")
"""


@unittest.skipUnless(sandbox.available(), "requires the macOS OS sandbox")
class PilotTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "base"
        self.candidate = self.root / "candidate"
        self._fixture(self.base, BASE)
        self._fixture(self.candidate, BASE + SEARCH)

    def _fixture(self, path, cli):
        path.mkdir(exist_ok=True)
        (path / "readinglist.py").write_text(cli, encoding="utf-8")
        (path / "store.py").write_text(STORE, encoding="utf-8")

    def _verify(self):
        return pilot.verify(self.base, self.candidate, pilot.prepare(self.base)["baseline_sha256"])

    def test_verified_delta_passes_and_reports_exact_baseline(self):
        prepared = pilot.prepare(self.base)
        self.assertIn("PBI-001", prepared["brief"])
        self.assertIn(json.dumps(BASE, ensure_ascii=False), prepared["brief"])
        result = self._verify()
        self.assertEqual(result["checks"], dict.fromkeys(("RL-1", "RL-2", "RL-3", "RL-4"), "PASS"))
        self.assertIn("RL-4", result["updated_spec"])
        self.assertEqual((self.base / "readinglist.py").read_text(), BASE)
        self.assertFalse((self.base / "books.json").exists())
        self.assertNotEqual(result["baseline_sha256"], result["candidate_sha256"])
        self.assertIn("+++ b/readinglist.py", result["patch"])

    def test_changed_baseline_is_blocked(self):
        sha = pilot.prepare(self.base)["baseline_sha256"]
        self._fixture(self.base, BASE + "\n")
        with self.assertRaisesRegex(QAFailure, "baseline changed"):
            pilot.verify(self.base, self.candidate, sha)

    def test_persistence_regression_blocks_a_candidate_with_working_search(self):
        self._fixture(self.candidate, (BASE + SEARCH).replace("save(books)", "pass"))
        with self.assertRaisesRegex(QAFailure, "missing after restart"):
            self._verify()

    def test_case_sensitive_search_is_blocked(self):
        self._fixture(self.candidate, BASE + SEARCH.replace(".casefold()", ""))
        with self.assertRaisesRegex(QAFailure, "did not match"):
            self._verify()

    def test_search_that_rewrites_existing_data_is_blocked(self):
        self._fixture(self.candidate, BASE + SEARCH.replace("        if not matches:", "        save(books[:1])\n        if not matches:"))
        with self.assertRaisesRegex(QAFailure, "modified baseline storage"):
            self._verify()

    def test_no_change_is_blocked(self):
        self._fixture(self.candidate, BASE)
        with self.assertRaisesRegex(QAFailure, "no changes"):
            self._verify()


class PatchTests(unittest.TestCase):
    def test_keeps_git_no_newline_markers(self):
        patch = pilot._patch({"x.py": "old"}, {"x.py": "new"})
        self.assertEqual(patch.count("\\ No newline at end of file\n"), 2)
