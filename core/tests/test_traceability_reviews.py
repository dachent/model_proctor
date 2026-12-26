"""S11f-A: the reviews beside the registry are public text.

The second readers' rows are copied into `docs/traceability/reviews/` so a part
can name its review beside the registry. The repository is public: a review may
name a repository path, and nothing of the machine it was read on -- no drive
letter, no user folder, no scratch or clone location.
"""
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REVIEWS = ROOT / "docs" / "traceability" / "reviews"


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


if __name__ == "__main__":
    unittest.main()
