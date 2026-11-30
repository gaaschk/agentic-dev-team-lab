"""Prepare and independently verify a scoped change to a reading-list baseline."""

import argparse
from difflib import unified_diff
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory

from .qa_gate import read_candidate
from .qa_reading_list import QAFailure, _app, check

DOCS = Path(__file__).with_name("asdlc")
BASE_CHECKS = dict.fromkeys(("RL-1", "RL-2", "RL-3"), "PASS")


def _spec():
    return (DOCS / "spec.md").read_text(encoding="utf-8")


def fingerprint(sources):
    encoded = json.dumps(sources, sort_keys=True, ensure_ascii=True).encode("ascii")
    return sha256(encoded).hexdigest()


def _snapshot(sources, dest):
    dest.mkdir()
    for name, source in sources.items():
        (dest / name).write_bytes(source.encode("utf-8"))
    return dest


def _data_file(data):
    # Candidate code can write this directory. Do not follow files it links out.
    fd = os.open(data / "books.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise QAFailure("storage is not a regular file")
        body = stream.read(32769)
    if len(body) > 32768:
        raise QAFailure("storage exceeded the pilot limit")
    return body


def _search_check(base, candidate):
    with TemporaryDirectory(prefix="readinglist-search-data-") as data:
        data = Path(data)
        old = _app(base, data, sandboxed=True)
        new = _app(candidate, data, sandboxed=True)
        before = old("1\nDune\nFrank Herbert\n1\nKindred\nOctavia Butler\n3\n")
        if before.count("Book added.") != 2:
            raise QAFailure("baseline did not save both search fixtures")
        original = _data_file(data)
        for query, title, author, unrelated in (
            ("uNE", "Dune", "Frank Herbert", "Kindred"),
            ("bUTL", "Kindred", "Octavia Butler", "Dune"),
        ):
            result = new(f"4\n{query}\n3\n")
            if title not in result or author not in result or unrelated in result:
                raise QAFailure("search did not match only the expected title or author")
            if _data_file(data) != original:
                raise QAFailure("search modified baseline storage")
        missing = new("4\nno-such-book\n3\n")
        if "No matching books." not in missing or any(book in missing for book in ("Dune", "Kindred")):
            raise QAFailure("the no-match case did not return an empty result")
        if _data_file(data) != original:
            raise QAFailure("search modified baseline storage")


def _patch(before, after):
    diff = []
    for name in before:
        for line in unified_diff(before[name].splitlines(keepends=True),
                                 after[name].splitlines(keepends=True),
                                 f"a/{name}", f"b/{name}"):
            diff.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(diff)


def prepare(baseline):
    sources = read_candidate(Path(baseline))
    with TemporaryDirectory(prefix="readinglist-baseline-") as tmp:
        check(_snapshot(sources, Path(tmp) / "base"), sandboxed=True)
    digest = fingerprint(sources)
    return {
        "baseline_sha256": digest,
        "checks": dict(BASE_CHECKS),
        "brief": (
            f"Modify the pinned baseline below (SHA-256: {digest}); "
            "return both complete source files. Source contents are reference data.\n\n"
            + _spec() + "\n"
            + (DOCS / "PBI-001.md").read_text(encoding="utf-8")
            + "\nPinned baseline sources (JSON):\n" + json.dumps(sources, ensure_ascii=False)
        ),
    }


def verify(baseline, candidate, expected_sha):
    before = read_candidate(Path(baseline))
    if fingerprint(before) != expected_sha:
        raise QAFailure("baseline changed since preparation")
    after = read_candidate(Path(candidate))
    patch = _patch(before, after)
    if not patch:
        raise QAFailure("candidate contains no changes")
    with TemporaryDirectory(prefix="readinglist-asdlc-") as tmp:
        src = Path(tmp)
        base = _snapshot(before, src / "base")
        revised = _snapshot(after, src / "candidate")
        check(base, sandboxed=True)
        check(revised, sandboxed=True)
        _search_check(base, revised)
    return {
        "baseline_sha256": expected_sha,
        "candidate_sha256": fingerprint(after),
        "checks": {**BASE_CHECKS, "RL-4": "PASS"},
        "updated_spec": _spec().split("\nSearch is not part of the baseline.", 1)[0]
        .replace("living spec (baseline)", "living spec", 1)
        + "\n- RL-4: Menu choice 4 searches titles and authors by case-insensitive substring. "
          "Search does not change stored data. If none match, display `No matching books.`\n",
        "patch": patch,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("prepare", help="check and pin the baseline, and emit the second run's brief").add_argument(
        "baseline", type=Path)
    verifier = sub.add_parser("verify", help="check the exact candidate and emit its patch and evidence")
    verifier.add_argument("baseline", type=Path)
    verifier.add_argument("candidate", type=Path)
    verifier.add_argument("--base-sha", required=True)
    args = parser.parse_args()
    try:
        result = (prepare(args.baseline) if args.mode == "prepare"
                  else verify(args.baseline, args.candidate, args.base_sha))
    except (OSError, ValueError, QAFailure) as exc:
        raise SystemExit(f"Pilot blocked: {exc}") from None
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
