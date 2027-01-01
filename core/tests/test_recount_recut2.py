"""The recut's second pass (S4-train9): the list the guard reads, and the writer.

Finding 1: the writer hashed the part's own `test` list, not the nodes the
accepted row names -- accepted rows cited test files the list did not name, so a
change to such a file moved no hash. Finding 9: the writer rewrote the register
on every run, its crash test never interrupted the writer, and an open row's
review was written as read without being read.

This file holds the promises that answer those, at the shipped command:

* the list a part carries names every node its accepted row cites, and a record
  that would enter a part while leaving a cited node unnamed is refused
  (`Standing` on the register, `Cited` on a record);
* a second run that changes nothing does not write the file at all, and a run
  killed between two parts leaves the register untouched for the next run
  (`Twice`);
* an open row whose review cannot be read is held and named, never written as
  read (`Open`).
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
ROOT = CORE.parent
for path in (CORE, ROOT / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import recount_o52  # noqa: E402
import traceability_report as tr  # noqa: E402

REGISTRY = ROOT / "docs" / "traceability" / "at-registry.json"
RECORD = ROOT / "docs" / "traceability" / "recount-recut.json"
REVIEWS = REGISTRY.parent / "reviews"
MARK = "recut:"

#: One part of a plan, and the registry around it, small enough to cut at.
ONE = {"was_ids": {}, "entries": {"DEMO-9": {
    "step": "S4", "status": "built", "rows": [],
    "parts": [{"text": "a clause of a plan, one sentence long", "note": "",
               "test": ["core/tests/test_recount_recut2.py::Cited"]}]}}}

#: The row's own words: the part, the node it names, a cut, and PROVEN.
ROW = ("| part DEMO-9#1 | core/tests/test_recount_recut2.py::Cited%s | "
       "cut: the rule made false | AssertionError: 1 != 0 | PROVEN |")

#: A test node as a reader's row writes it: the file and the name inside it.
NODE = re.compile(r"[\w./\\-]+\.py::[\w.]+")


def nodes_in(words):
    """Every test node the words name, in order, once each."""
    return list(dict.fromkeys(one.replace("\\", "/")
                              for one in NODE.findall(str(words or ""))))


def made(prefix="recut2-"):
    """A folder of this test's own, removed afterwards."""
    return Path(tempfile.mkdtemp(prefix=prefix))


def shop(folder, checked=None):
    """A registry, a record and a reviews folder beside it."""
    reviews = folder / "reviews"
    reviews.mkdir(exist_ok=True)
    data = json.loads(json.dumps(ONE))
    if checked is not None:
        data["entries"]["DEMO-9"]["parts"][0]["checked_by"] = checked
    (folder / "at-registry.json").write_text(json.dumps(data, indent=2),
                                             encoding="utf-8")
    return folder / "at-registry.json", reviews


def command(folder, registry, reviews, record):
    """The shipped command over one folder; (exit code, what it printed)."""
    (folder / "recount.json").write_text(json.dumps(record, indent=2),
                                         encoding="utf-8")
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        code = recount_o52.main(["--record", str(folder / "recount.json"),
                                 "--registry", str(registry),
                                 "--reviews", str(reviews),
                                 "--root", str(ROOT)])
    text = printed.getvalue()
    start = text.find("{")
    answer = json.loads(text[start:text.rfind("}") + 1]) if start >= 0 else {}
    return code, answer


class Standing(unittest.TestCase):
    def test_every_part_lists_the_nodes_its_accepted_row_cites(self):
        """Finding 1, on the register: no accepted row cites an unnamed node."""
        record = json.loads(RECORD.read_text(encoding="utf-8"))["parts"]
        registry = json.loads(REGISTRY.read_text(encoding="utf-8"))["entries"]
        short = []
        for part_id, row in record.items():
            if row.get("after") != "enter":
                continue
            at_id, _, index = part_id.partition("#")
            part = registry[at_id]["parts"][int(index) - 1]
            refs = part.get("test")
            refs = [refs] if isinstance(refs, str) else list(refs or [])
            for node in nodes_in(row.get("words")):
                if node not in refs:
                    short.append("%s cites %s, its list does not name it"
                                 % (part_id, node))
        self.assertEqual(short, [], "\n".join(short[:10]))


class Cited(unittest.TestCase):
    def test_a_row_that_cites_a_node_the_list_does_not_name_is_refused(self):
        """Finding 1 at the tool: the unnamed node is a refusal, not a write."""
        folder = made()
        self.addCleanup(shutil.rmtree, str(folder), True)
        registry, reviews = shop(folder)
        words = ROW % "; core/tests/test_recount_recut2.py::Standing"
        (reviews / "demo.md").write_text(words + "\n", encoding="utf-8")
        before = registry.read_bytes()
        code, _ = command(folder, registry, reviews, {"mark": MARK, "parts": {
            "DEMO-9#1": {"after": "enter", "review": "demo.md",
                         "row": "demo.md:1", "verdict": "PROVEN",
                         "words": words, "base": "3c3dff9b"}}})
        self.assertEqual(code, 1, "the command accepted a row naming an "
                                  "unnamed node")
        self.assertEqual(registry.read_bytes(), before,
                         "the register was written for a refused part")

    def test_a_row_that_cites_only_named_nodes_is_written_with_its_hashes(self):
        """The other half: the list stands, and the hash covers what it names."""
        folder = made()
        self.addCleanup(shutil.rmtree, str(folder), True)
        registry, reviews = shop(folder)
        words = ROW % ""
        (reviews / "demo.md").write_text(words + "\n", encoding="utf-8")
        code, _ = command(folder, registry, reviews, {"mark": MARK, "parts": {
            "DEMO-9#1": {"after": "enter", "review": "demo.md",
                         "row": "demo.md:1", "verdict": "PROVEN",
                         "words": words, "base": "3c3dff9b"}}})
        self.assertEqual(code, 0)
        part = json.loads(registry.read_text(encoding="utf-8"))["entries"][
            "DEMO-9"]["parts"][0]
        self.assertEqual(part["test"], ["core/tests/test_recount_recut2.py::Cited"])
        self.assertEqual(part["checked_by"]["test_hash"],
                         [tr.test_source_hash(part["test"][0], ROOT)])


class Twice(unittest.TestCase):
    def setUp(self):
        self.folder = made()
        self.reviews = self.folder / "reviews"
        shutil.copytree(REVIEWS, self.reviews)
        self.registry = self.folder / "at-registry.json"
        whole = json.loads(RECORD.read_text(encoding="utf-8"))
        rows = sorted(whole["parts"].items())
        enters = [one for one in rows if one[1].get("after") == "enter"][:8]
        opens = [one for one in rows if one[1].get("after") != "enter"][:2]
        self.record = {"mark": MARK, "parts": dict(enters + opens)}
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))
        for part_id in self.record["parts"]:
            at_id, _, index = part_id.partition("#")
            part = data["entries"][at_id]["parts"][int(index) - 1]
            row = self.record["parts"][part_id]
            if row.get("after") == "enter":
                refs = part.get("test")
                refs = [refs] if isinstance(refs, str) else list(refs or [])
                row["test"] = refs + [one for one in nodes_in(row.get("words"))
                                      if one not in refs]
            part.pop("checked_by", None)
            note = str(part.get("note") or "")
            cut = note.find(MARK)
            if cut >= 0:
                note = note[:cut].rstrip("; ").rstrip()
            if note:
                part["note"] = note
            else:
                part.pop("note", None)
        self.registry.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_a_second_run_that_changes_nothing_does_not_rewrite_the_file(self):
        """Finding 9: the same run twice leaves the file's own time alone."""
        code, first = command(self.folder, self.registry, self.reviews,
                              self.record)
        self.assertEqual(code, 0, first)
        self.assertGreater(first["written"], 0, first)
        before = self.registry.stat()
        code, second = command(self.folder, self.registry, self.reviews,
                               self.record)
        self.assertEqual(code, 0, second)
        self.assertEqual((second["written"], second["open"]), (0, 0), second)
        after = self.registry.stat()
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns,
                         "the second run rewrote the register")
        self.assertEqual(after.st_size, before.st_size)

    def test_the_writer_killed_between_two_parts_leaves_the_register_alone(self):
        """Finding 9: the crash is a real one -- the writer is killed mid-run."""
        before = self.registry.read_bytes()
        child = self.folder / "child.py"
        child.write_text(CHILD, encoding="utf-8")
        (self.folder / "recount.json").write_text(
            json.dumps(self.record, indent=2), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-B", str(child), str(self.folder), str(ROOT)],
            capture_output=True, text=True, timeout=300,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(done.returncode, 9, done.stdout + done.stderr)
        self.assertIn("killed after part 1", done.stdout, done.stdout)
        self.assertEqual(self.registry.read_bytes(), before,
                         "a killed run wrote into the register")
        self.assertEqual([one.name for one in self.folder.iterdir()
                          if one.name.endswith(".r52tmp")], [],
                         "a killed run left its temporary file behind")
        # the next run writes every entered part, once, and withdraws nothing
        entries = sum(1 for row in self.record["parts"].values()
                      if row["after"] == "enter")
        code, again = command(self.folder, self.registry, self.reviews,
                              self.record)
        self.assertEqual(code, 0, again)
        self.assertEqual(again["written"], entries, again)
        self.assertEqual(again["held"], [], again)
        code, third = command(self.folder, self.registry, self.reviews,
                              self.record)
        self.assertEqual(code, 0, third)
        self.assertEqual(third["written"], 0, third)


#: A child that runs the writer and is killed between part 1 and part 2.
CHILD = '''\
import json
import os
import sys
from pathlib import Path

here = Path(sys.argv[1])
repo = Path(sys.argv[2])
for one in (str(repo / "core"), str(repo / "scripts")):
    sys.path.insert(0, one)
import recount_o52

original = recount_o52._segment
seen = {"count": 0}


def killed(row, mark):
    answer = original(row, mark)
    seen["count"] += 1
    if seen["count"] == 1:
        sys.stdout.write("killed after part 1\\n")
        sys.stdout.flush()
        os._exit(9)
    return answer


recount_o52._segment = killed
record = json.loads((here / "recount.json").read_text(encoding="utf-8"))
recount_o52.apply(record, here / "at-registry.json", repo, here / "reviews")
sys.stdout.write("finished\\n")
'''


class Open(unittest.TestCase):
    def test_an_open_row_whose_review_cannot_be_read_is_held(self):
        """Finding 9: the reason is written only when the review was read."""
        folder = made()
        self.addCleanup(shutil.rmtree, str(folder), True)
        older = {"review": "older.md", "row": "older.md:1",
                 "words": "an older row", "test_hash": ["x"]}
        registry, reviews = shop(folder, checked=older)
        before = registry.read_bytes()
        code, _ = command(folder, registry, reviews, {"mark": MARK, "parts": {
            "DEMO-9#1": {"after": "open", "review": "no-such.md",
                         "row": "no-such.md:4", "verdict": "PARTLY",
                         "why": "the half that is missing"}}})
        self.assertEqual(code, 1, "an unread review was taken as read")
        self.assertEqual(registry.read_bytes(), before,
                         "an unread review was written as read")

    def test_an_open_row_the_review_holds_is_written_with_the_reason(self):
        """The other half: a review that can be read, and the reason stands."""
        folder = made()
        self.addCleanup(shutil.rmtree, str(folder), True)
        older = {"review": "older.md", "row": "older.md:1",
                 "words": "an older row", "test_hash": ["x"]}
        registry, reviews = shop(folder, checked=older)
        (reviews / "demo.md").write_text(ROW % "" + "\n", encoding="utf-8")
        code, _ = command(folder, registry, reviews, {"mark": MARK, "parts": {
            "DEMO-9#1": {"after": "open", "review": "demo.md",
                         "row": "demo.md:1", "verdict": "PARTLY",
                         "why": "the half that is missing"}}})
        self.assertEqual(code, 0)
        part = json.loads(registry.read_text(encoding="utf-8"))["entries"][
            "DEMO-9"]["parts"][0]
        self.assertNotIn("checked_by", part)
        self.assertIn("the half that is missing", part["note"])


if __name__ == "__main__":
    unittest.main()
