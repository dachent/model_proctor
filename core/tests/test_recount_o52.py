"""The recount of the traceability register (S4-O52).

Every part is one clause of the plan and one outside reader's row. At this head
the report accepts only some of them, because a review row can be refused (no
whole row, no cut, a verdict that does not accept) or because the code it cut
moved after the row was written. The recount writes down, per part, which of the
two it is: an entry, or a part left open with the half it is missing named. Its
record is `docs/traceability/recount-r52.json`; `scripts/recount_o52.py` writes
the registry from it. A later pass writes a record of its own
(`recount-recut.json`, S4-train8), and where it read a part its row replaces the
older one. This file holds the three promises that make that a result rather
than a claim:

* every part the report does not accept stands open in the newest record that
  read it, an `enter` row is one the report accepts, and an `open` row is one it
  does not (Record);
* a second run writes nothing, and a run cut off after one part leaves nothing
  half written or withdrawn for the next run (Twice);
* a review the tool cannot read is held and named, never entered (Unreadable).
"""
import json
import shutil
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
RECORD = ROOT / "docs" / "traceability" / "recount-r52.json"
RECORDS = (RECORD, REGISTRY.parent / "recount-recut.json")
REVIEWS = REGISTRY.parent / "reviews"


def load():
    return json.loads(RECORD.read_text(encoding="utf-8"))


def rows_by_part():
    """Every record's rows, oldest first: the newest pass that read a part wins."""
    out = {}
    for path in RECORDS:
        body = json.loads(path.read_text(encoding="utf-8"))
        for part_id, row in body["parts"].items():
            out[part_id] = row
    return out


def parts_of(registry):
    """Every built part as (part id, at id, index, the part) in registry order."""
    for at_id, entry in registry.items():
        if entry.get("status") != "built":
            continue
        for index, part in enumerate(entry.get("parts") or [], 1):
            yield "%s#%d" % (at_id, index), at_id, index, part


def state_of(part, at_id, index, reviews):
    """The shipped report's own answer for one part, with the plan quote aside."""
    steps = [str(part["remaining"])] if part.get("remaining") else []
    notes, gaps = [], []
    return tr._part_state(part, at_id, index, ROOT, "", steps, [], notes, gaps,
                          "", reviews)


class Record(unittest.TestCase):
    def test_every_part_the_report_refuses_is_recorded_and_every_entry_stands(self):
        registry = tr.load_registry(REGISTRY)["entries"]
        record = rows_by_part()
        reviewed = REGISTRY.parent / "reviews"
        for part_id, at_id, index, part in parts_of(registry):
            state = state_of(part, at_id, index, reviewed)
            if state == tr.CHECKED:
                continue
            if part.get("receipt") is not None:
                # a part a receipt shows is answered by the receipt, not by a
                # row: MRG-1#3 is void whatever its record says
                continue
            self.assertIn(part_id, record,
                          "%s is not accepted by the report and the record does "
                          "not name it" % part_id)
            self.assertEqual(record[part_id]["after"], "open",
                             "%s is recorded as entered but the report does not "
                             "accept it" % part_id)
            self.assertTrue(record[part_id].get("why"),
                            "%s is open and the record names no missing half"
                            % part_id)
        for part_id, row in record.items():
            self.assertEqual(row["after"] in ("enter", "open"), True, part_id)
            if row["after"] != "enter":
                continue
            at_id, _, index = part_id.partition("#")
            entry = registry[at_id]
            part = entry["parts"][int(index) - 1]
            state = state_of(part, at_id, int(index), reviewed)
            if part.get("receipt") is not None:
                continue
            self.assertEqual(state, tr.CHECKED,
                             "%s is recorded as entered and the report does not "
                             "accept it" % part_id)


class Twice(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="recount-"))
        self.reviews = self.folder / "reviews"
        shutil.copytree(REVIEWS, self.reviews)
        self.registry = self.folder / "at-registry.json"
        self.record = load()
        # the register before this lane: no entry and no note of the recount
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))
        for part_id in self.record["parts"]:
            at_id, _, index = part_id.partition("#")
            part = data["entries"][at_id]["parts"][int(index) - 1]
            part.pop("checked_by", None)
            note = str(part.get("note") or "")
            cut = note.find("r52:")
            if cut >= 0:
                note = note[:cut].rstrip("; ").rstrip()
            if note:
                part["note"] = note
            else:
                part.pop("note", None)
        self.registry.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_a_second_run_writes_nothing_and_a_crash_leaves_no_half_entry(self):
        entries = sum(1 for row in self.record["parts"].values()
                      if row["after"] == "enter")
        first = recount_o52.apply(self.record, self.registry, ROOT, self.reviews)
        # a row of this pass that cites a node the part's list does not name is
        # refused by name (S4-train9, finding 1); every other row is written
        self.assertEqual(first["written"] + len(first["held"]), entries, first)
        for part_id in first["held"]:
            self.assertIn("cites", first["why"][part_id], first["why"][part_id])
        once = self.registry.read_bytes()
        second = recount_o52.apply(self.record, self.registry, ROOT, self.reviews)
        self.assertEqual(second["written"], 0, "the second run wrote again")
        self.assertEqual(self.registry.read_bytes(), once)
        # a run cut off after one part: that part is missing, the rest stand
        data = json.loads(once.decode("utf-8"))
        at_id, _, index = max(
            part_id for part_id, row in self.record["parts"].items()
            if row["after"] == "enter").partition("#")
        lost = data["entries"][at_id]["parts"][int(index) - 1]
        kept = lost.pop("checked_by")
        self.registry.write_text(json.dumps(data), encoding="utf-8")
        again = recount_o52.apply(self.record, self.registry, ROOT, self.reviews)
        self.assertEqual(again["written"], 1)
        after = json.loads(self.registry.read_text(encoding="utf-8"))
        restored = after["entries"][at_id]["parts"][int(index) - 1]["checked_by"]
        self.assertEqual(restored["words"], kept["words"])


class Unreadable(unittest.TestCase):
    def test_a_review_that_cannot_be_read_is_held_and_named(self):
        folder = Path(tempfile.mkdtemp(prefix="recount-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        reviews = folder / "reviews"
        reviews.mkdir()
        registry = folder / "at-registry.json"
        shutil.copy(REGISTRY, registry)
        before = json.loads(registry.read_text(encoding="utf-8"))
        part = before["entries"]["AB-1"]["parts"][0]
        was = part.get("checked_by")
        record = {"parts": {"AB-1#1": {
            "after": "enter", "review": "docs/traceability/reviews/no-such.md",
            "row": "the row at no-such.md:1", "base": "3e9e7e74"}}}
        answer = recount_o52.apply(record, registry, ROOT, reviews)
        self.assertEqual(answer["held"], ["AB-1#1"])
        self.assertIn("no-such.md", answer["why"]["AB-1#1"])
        self.assertEqual(answer["written"], 0)
        after = json.loads(registry.read_text(encoding="utf-8"))
        self.assertEqual(after["entries"]["AB-1"]["parts"][0].get("checked_by"), was)


if __name__ == "__main__":
    unittest.main()
