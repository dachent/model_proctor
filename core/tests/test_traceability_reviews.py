"""S11f-A: the reviews beside the registry are public text.

The second readers' rows are copied into `docs/traceability/reviews/` so a part
can name its review beside the registry. The repository is public: a review may
name a repository path, and nothing of the machine it was read on -- no drive
letter, no user folder, no scratch or clone location.
"""
import json
import re
import shutil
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
    def test_a_refused_check_is_never_silent(self):
        """Every recorded check the report does not accept is named, with its why.

        F-01 (n110) tightened what a `checked_by` must be -- one whole row or
        record of the review, naming the part, with a line pointer, a cut and an
        accepting verdict -- and at this head most of the registry's recorded
        checks are refused by it. That is the finding, not something to hide:
        the registry is re-entered from the new audits. What this node holds is
        that no refusal is SILENT: each part the report does not accept is named
        in its notes, with the reason, and never counted as checked. It walks
        the committed registry and asks the report's own `_part_state`, so the
        rule is called, not copied.
        """
        entries = tr.load_registry(
            ROOT / "docs/traceability/at-registry.json")["entries"]
        steps = ["S0", "S-IMP", "V1", "S3", "FS", "S-FX", "S1a", "S1b", "S2",
                 "S2-IF", "S4", "S5", "S6", "S7a", "S7b", "S8", "S9", "S10",
                 "S-PLN", "S-E2Ea", "S-E2Eb", "S11-inc", "S11f"]
        silent, refused = [], []
        for at_id, entry in entries.items():
            for index, part in enumerate(entry.get("parts") or [], 1):
                if not part.get("checked_by") or part.get("receipt") \
                        or part.get("remaining"):
                    continue
                notes, gaps = [], []
                state = tr._part_state(part, at_id, index, ROOT, "", steps, (),
                                       notes, gaps, reviews=REVIEWS)
                if state == tr.CHECKED:
                    continue
                refused.append("%s#%d" % (at_id, index))
                if not notes and not gaps:
                    silent.append("%s#%d" % (at_id, index))
        self.assertEqual(silent, [], "a refused check with no reason: %s"
                         % ", ".join(silent))
        self.assertTrue(refused, "the registry holds no recorded check at all")


class Quoting(unittest.TestCase):
    """F-01: the quoted words must be the reviewer's own row, and it must name
    the part.

    The registry's `checked_by.words` was accepted while it merely stood
    anywhere in the review file -- a table header, a neighbour's row, a heading
    with no cut all passed. The rule now: the words are one whole row (or one
    whole record, in the second readers' files); the row names this part, by
    its own label or by the label a mapping line translates to it; it is no
    heading, table header or separator; `checked_by.row` points at the line
    where the words stand; and it carries an accepting verdict (PARTLY,
    PARTIAL, HOLLOW, CITATION, NOT PROVEN, DISAGREE and REFUSE never accept). A
    row that names no cut is a **reading**: printed `read, not cut`, never
    counted as checked.
    """

    REF = ("core/tests/test_traceability_reviews.py"
           "::Reviews.test_every_review_leaves_the_machine_out")

    ROW = ("| part A#1 | a clause of the plan | `core/x.py:1` `if found:` -> "
           "`if False:` | `FAILED` | **PROVEN** |")
    HEADER = "| part | text | node | cut | verdict |"
    SEPARATOR = "|---|---|---|---|---|"
    HEADING = "## Part A#1 — the clause, and nothing is cut here"
    NEIGHBOUR = ("| part A#2 | another clause | `core/y.py:2` `a` -> `b` | "
                 "`FAILED` | **PROVEN** |")
    PARTLY = ("| part A#1 | a clause of the plan | `core/x.py:1` `if found:` -> "
              "`if False:` | `FAILED` | **PARTLY** |")

    def state(self, review_text, words, row, at="A", index=1):
        tmp = Path(tempfile.mkdtemp(prefix="s11-quote-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "rev.md").write_text(review_text, encoding="utf-8")
        part = {"text": "a clause of the plan", "test": [self.REF],
                "checked_by": {"review": "rev.md", "row": row, "words": words,
                               "test_hash": [tr.test_source_hash(self.REF, ROOT)]}}
        notes, gaps = [], []
        state = tr._part_state(part, at, index, ROOT, "", (), (), notes, gaps,
                               reviews=tmp)
        return state, "; ".join(notes + gaps)

    def test_the_clean_twin_is_checked(self):
        text = self.HEADER + "\n" + self.SEPARATOR + "\n" + self.ROW + "\n"
        state, why = self.state(text, self.ROW, "the row at rev.md:3")
        self.assertEqual((state, why), (tr.CHECKED, ""))

    def test_a_record_of_several_lines_is_read(self):
        text = ("## Reading of A#1\n\n"
                "- part: A#1\n"
                "- cut: `core/x.py:1` `if found:` -> `if False:`\n"
                "- verdict: AGREE, the node reds\n\n"
                "## Reading of A#2\n\n- part: A#2\n- verdict: AGREE\n")
        record = ("- part: A#1\n"
                  "- cut: `core/x.py:1` `if found:` -> `if False:`\n"
                  "- verdict: AGREE, the node reds")
        state, why = self.state(text, record, "the record at rev.md:3")
        self.assertEqual((state, why), (tr.CHECKED, ""))

    def test_a_mapping_line_translates_a_label(self):
        mapping = ("Registry numbering: `A#0` is the registry's `A#1`.")
        row = self.ROW.replace("part A#1", "part A#0")
        text = mapping + "\n\n" + self.HEADER + "\n" + self.SEPARATOR + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:5")
        self.assertEqual((state, why), (tr.CHECKED, ""))

    def test_a_table_header_is_refused(self):
        text = self.HEADER + "\n" + self.SEPARATOR + "\n" + self.ROW + "\n"
        state, why = self.state(text, self.HEADER, "the row at rev.md:1")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("header", why)

    def test_a_separator_is_refused(self):
        text = self.HEADER + "\n" + self.SEPARATOR + "\n" + self.ROW + "\n"
        state, why = self.state(text, self.SEPARATOR, "the row at rev.md:2")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("separator", why)

    def test_a_heading_is_refused(self):
        text = self.HEADING + "\n\n" + self.ROW + "\n"
        state, why = self.state(text, self.HEADING, "the row at rev.md:1")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("heading", why)

    def test_a_neighbours_row_is_refused(self):
        text = (self.HEADER + "\n" + self.SEPARATOR + "\n" + self.ROW + "\n"
                + self.NEIGHBOUR + "\n")
        state, why = self.state(text, self.NEIGHBOUR, "the row at rev.md:4")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("names no part", why)

    def test_a_row_pointer_that_names_another_line_is_refused(self):
        text = self.HEADER + "\n" + self.SEPARATOR + "\n" + self.ROW + "\n"
        state, why = self.state(text, self.ROW, "the row at rev.md:9")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("line 3", why)

    def test_a_refusing_verdict_is_refused(self):
        text = self.HEADER + "\n" + self.SEPARATOR + "\n" + self.PARTLY + "\n"
        state, why = self.state(text, self.PARTLY, "the row at rev.md:3")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("verdict", why)

    def test_a_row_that_names_no_cut_is_a_reading(self):
        row = ("| part A#1 | a clause of the plan | the node asserts it | - | "
               "**AGREE** |")
        text = self.HEADER + "\n" + self.SEPARATOR + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual(state, tr.READ)
        self.assertIn("no cut", why)


if __name__ == "__main__":
    unittest.main()
