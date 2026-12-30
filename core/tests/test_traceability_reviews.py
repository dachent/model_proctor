"""S11f-A: the reviews beside the registry are public text.

The second readers' rows are copied into `docs/traceability/reviews/` so a part
can name its review beside the registry. The repository is public: a review may
name a repository path, and nothing of the machine it was read on -- no drive
letter, no user folder, no scratch or clone location.
"""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REVIEWS = ROOT / "docs" / "traceability" / "reviews"
sys.path.insert(0, str(ROOT / "core"))

import traceability_report as tr  # noqa: E402


def machine_paths(text):
    """Every place the text leaves the repository: (line number, what)."""
    rules = (
        ("drive letter", re.compile(r"\b[A-Za-z]:[\\/]")),
        ("user folder", re.compile(r"(?i)[\\/]users[\\/]|[\\/]home[\\/]"
                                   r"|%USERPROFILE%")),
        ("scratch or clone", re.compile(r"(?i)scratch[\\/]bvharness"
                                        r"|lanes[\\/]s1")),
    )
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        for name, rule in rules:
            match = rule.search(line)
            if match:
                out.append((number, name))
    return out


class Scanner(unittest.TestCase):
    def test_a_drive_letter_is_refused(self):
        self.assertEqual(machine_paths("base: C:\\work\\repo\n"),
                         [(1, "drive letter")])

    def test_a_user_folder_is_refused(self):
        for line in ("/home/someone/repo", "C:" + "\\Users\\someone\\a.md",
                     "%USERPROFILE%\\a"):
            with self.subTest(line=line):
                self.assertTrue(machine_paths(line), line)

    def test_a_scratch_or_clone_location_is_refused(self):
        self.assertTrue(machine_paths("read in scratch/bvharness/lanes/s1/S4"))

    def test_a_repository_path_is_allowed(self):
        self.assertEqual(machine_paths(
            "core/tests/test_paths.py::PathResolveTest and "
            "packages/arguspilot/tests/test_gov_dispatch.py:72\n"), [])


class Reviews(unittest.TestCase):
    def test_every_review_leaves_the_machine_out(self):
        files = sorted(REVIEWS.glob("*.md"))
        self.assertTrue(files, "no review file is committed")
        for path in files:
            with self.subTest(path=path.name):
                found = machine_paths(path.read_text(encoding="utf-8"))
                self.assertEqual(found, [], "%s: %r" % (path.name, found))

    def test_the_two_second_readers_are_here(self):
        names = {path.name for path in REVIEWS.glob("*.md")}
        self.assertTrue({"second-abde.md", "second-c.md"} <= names, names)


class CommittedChecks(unittest.TestCase):
    def test_a_recorded_check_is_one_the_report_accepts(self):
        """Every `checked_by` in the committed registry is one the report accepts.

        A part that carries `checked_by` but that the shipped report demotes --
        the review's words not in its own file, the review file not beside the
        registry, a test source that moved since the hash was recorded -- is a
        check nobody can see: the report prints it `named` and never counts it.
        The state is read from the report's own `_part_state`, not from a copy of
        its rule; on the unrepaired registry of 2026-12-30 this named 43 parts.
        """
        entries = tr.load_registry(
            ROOT / "docs/traceability/at-registry.json")["entries"]
        steps = ["S0", "S-IMP", "V1", "S3", "FS", "S-FX", "S1a", "S1b", "S2",
                 "S2-IF", "S4", "S5", "S6", "S7a", "S7b", "S8", "S9", "S10",
                 "S-PLN", "S-E2Ea", "S-E2Eb", "S11-inc", "S11f"]
        refused = []
        for at_id, entry in entries.items():
            for index, part in enumerate(entry.get("parts") or [], 1):
                if not part.get("checked_by") or part.get("receipt") \
                        or part.get("remaining"):
                    continue
                notes, gaps = [], []
                state = tr._part_state(part, at_id, index, ROOT, "", steps, (),
                                       notes, gaps, reviews=REVIEWS)
                if state != tr.CHECKED:
                    refused.append("%s#%d: %s" % (at_id, index,
                                                  "; ".join(notes + gaps)))
        self.assertEqual(refused, [], chr(10).join(refused))


if __name__ == "__main__":
    unittest.main()
