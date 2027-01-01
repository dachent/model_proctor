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
        silent, refused, seen = [], [], 0
        for at_id, entry in entries.items():
            for index, part in enumerate(entry.get("parts") or [], 1):
                if not part.get("checked_by") or part.get("receipt") \
                        or part.get("remaining"):
                    continue
                notes, gaps = [], []
                state = tr._part_state(part, at_id, index, ROOT, "", steps, (),
                                       notes, gaps, reviews=REVIEWS)
                seen += 1
                if state == tr.CHECKED:
                    continue
                refused.append("%s#%d" % (at_id, index))
                if not notes and not gaps:
                    silent.append("%s#%d" % (at_id, index))
        self.assertEqual(silent, [], "a refused check with no reason: %s"
                         % ", ".join(silent))
        self.assertTrue(seen, "the registry holds no recorded check at all")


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

    def state(self, review_text, words, row, at="A", index=1, name="rev.md"):
        tmp = Path(tempfile.mkdtemp(prefix="s11-quote-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / name).write_text(review_text, encoding="utf-8")
        part = {"text": "a clause of the plan", "test": [self.REF],
                "checked_by": {"review": name, "row": row, "words": words,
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
        self.assertIn("another part", why)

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


class QuotingTight(unittest.TestCase):
    """n111 A: five holes left in F-01's rule, one node each.

    1. A label is one whole id, never a substring (`A#1` stands inside `A#10`).
    2. The label must be the row's OWN cell (or the record's `part:` line); a
       row about another part that mentions this one in its prose names nobody.
    3. In a file with a mapping line, only the mapped labels count: a file that
       says its `A#1` is the registry's `A#2` has no row for `A#1` labelled
       `A#2`, and an unmapped label is refused when the file states nothing.
    4. "no cut", "names no cut" and "not cut" are not a cut; and a second
       reader's record is always a reading -- nobody ran it.
    5. The verdict is the row's verdict cell (the last cell holding a verdict
       word), never a word quoted in another cell.
    """

    REF = Quoting.REF
    HEADER = Quoting.HEADER
    SEP = Quoting.SEPARATOR

    def state(self, review_text, words, row, at="A", index=1, name="rev.md"):
        return Quoting.state(self, review_text, words, row, at=at, index=index,
                             name=name)

    def test_a_label_inside_a_longer_id_is_not_this_part(self):
        row = ("| part A#10 | another clause | `core/x.py:1` `a` -> `b` | "
               "`FAILED` | **PROVEN** |")
        text = self.HEADER + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("another part", why)

    def test_a_row_about_another_part_that_mentions_this_one_is_refused(self):
        row = ("| part A#2 | A#1 is shown elsewhere in this file | "
               "`core/x.py:1` `a` -> `b` | `FAILED` | **PROVEN** |")
        text = self.HEADER + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("another part", why)

    def test_a_mapped_file_does_not_accept_the_raw_id(self):
        mapping = "Registry numbering: `A#1` is the registry's `A#2`."
        row = ("| part A#2 | the clause A#1 of the plan | `core/x.py:1` `a` -> "
               "`b` | `FAILED` | **PROVEN** |")
        text = mapping + "\n\n" + self.HEADER + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:5")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("another part", why)

    def test_an_unmapped_label_in_a_mapped_file_is_refused(self):
        mapping = "Registry numbering: `A#1` is the registry's `A#2`."
        row = ("| part A#7 | the clause A#1 of the plan | `core/x.py:1` `a` -> "
               "`b` | `FAILED` | **PROVEN** |")
        text = mapping + "\n\n" + self.HEADER + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:5")
        self.assertEqual(state, tr.SHOWN_NAMED)

    def test_the_words_no_cut_are_not_a_cut(self):
        row = ("| part A#1 | the clause | `core/x.py::T.m` | no cut was made "
               "here | **PROVEN** |")
        text = self.HEADER + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual(state, tr.READ)

    def test_a_second_readers_record_is_always_a_reading(self):
        record = ("- part: A#1" + chr(10)
                  + "- cut: `core/x.py:1` `a` -> `b`" + chr(10)
                  + "- verdict: AGREE, the node reds")
        text = "## Reading of A#1" + chr(10) + chr(10) + record + chr(10)
        state, why = self.state(text, record, "the record at second-x.md:3",
                                name="second-x.md")
        self.assertEqual(state, tr.READ)

    def test_a_refusing_verdict_cell_later_in_the_row_wins(self):
        row = ("| part A#1 | the clause | `core/x.py:1` `a` -> `b` | it looked "
               "PROVEN | **PARTLY** |")
        text = self.HEADER + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("verdict", why)

    def test_a_verdict_word_in_a_quoted_cell_is_not_the_verdict(self):
        row = ("| part A#1 | the clause | `core/x.py:1` `a` -> `b` | the reader "
               "wrote CITATION beside it | **HOLDS** |")
        text = self.HEADER + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual((state, why), (tr.CHECKED, ""))


class CutColumn(unittest.TestCase):
    """n112: a table that names a cut column is read by that column.

    A non-empty cut cell other than "none", a dash or "not measured" IS the cut,
    whatever words it uses; a table without such a column keeps the word rule.
    """

    REF = Quoting.REF
    SEP = Quoting.SEPARATOR

    def state(self, review_text, words, row, at="A", index=1, name="rev.md"):
        return Quoting.state(self, review_text, words, row, at=at, index=index,
                             name=name)

    def test_a_cut_column_with_prose_is_a_cut(self):
        header = "| part | text | node | cut | red line | verdict |"
        row = ("| part A#1 | a clause of the plan | `core/x.py:1` | disable the "
               "gate in wiring | `FAILED` | **PROVEN** |")
        text = header + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual((state, why), (tr.CHECKED, ""))

    def test_an_empty_cut_cell_is_a_reading_even_with_the_word_cut_in_the_red_line(self):
        header = "| part | text | node | cut | red line | verdict |"
        row = ("| part A#1 | a clause of the plan | `core/x.py:1` | none | the "
               "cut was not needed; the node asserts it | **AGREE** |")
        text = header + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual(state, tr.READ)

    def test_a_table_without_a_cut_column_keeps_the_word_rule(self):
        header = "| part | text | node | result | verdict |"
        row = ("| part A#1 | a clause of the plan | `core/x.py:1` | the node "
               "asserts it | **AGREE** |")
        text = header + "\n" + self.SEP + "\n" + row + "\n"
        state, why = self.state(text, row, "the row at rev.md:3")
        self.assertEqual(state, tr.READ)


class HeaderlessCut(unittest.TestCase):
    """n115: a table with no header keeps this family's shape.

    Every audit of the ja22..jb26 family writes `id | text | node | cut | red |
    verdict` with no header line. With no header, a six-cell row's fourth cell
    is the cut column: a non-empty cell there is the cut (n112's rule), an empty
    one is a reading, and the naming and text rules are untouched.
    """

    REF = Quoting.REF

    def state(self, review_text, words, row, at="A", index=1):
        return Quoting.state(self, review_text, words, row, at=at, index=index)

    def test_a_headerless_six_cell_row_has_its_cut_at_the_fourth(self):
        row = ("| part A#1 | a clause of the plan | `core/x.py::T.m` | "
               "`core/x.py:278` `matches` returns `True` | `FAILED` | "
               "**PROVEN** |")
        text = row + "\n| part A#2 | other | `core/y.py::T.m` | cut | `FAILED` | "
        text += "**PROVEN** |\n"
        state, why = self.state(text, row, "the row at rev.md:1")
        self.assertEqual((state, why), (tr.CHECKED, ""))

    def test_a_headerless_row_with_an_empty_cut_cell_is_a_reading(self):
        row = ("| part A#1 | a clause of the plan | `core/x.py::T.m` | none | "
               "`FAILED` | **PROVEN** |")
        state, why = self.state(row + "\n", row, "the row at rev.md:1")
        self.assertEqual(state, tr.READ)

    def test_a_headerless_row_naming_another_part_is_refused(self):
        row = ("| part A#2 | a clause of the plan | `core/x.py::T.m` | "
               "`core/x.py:278` `matches` returns `True` | `FAILED` | "
               "**PROVEN** |")
        state, why = self.state(row + "\n", row, "the row at rev.md:1")
        self.assertEqual(state, tr.SHOWN_NAMED)
        self.assertIn("another part", why)


if __name__ == "__main__":
    unittest.main()
