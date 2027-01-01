"""The recut of the traceability register (S4-train8).

The register O52 left counted 83 parts on an outside reader's row that still
stood "because the code looks the same". The recut read each of them again, and
the 107 parts O52 left open: `recut-rc-1..4` at `3c3dff9b`, then `recut-rd-1..4`
at the heads that followed, whose row replaces the rc row of the same part. A
part comes back only from a row whose verdict is PROVEN; PARTLY and NOT PROVEN
stay open with the reader's own reason. This file holds the promises that make
that a result rather than a claim:

* an `enter` row is a row the shipped report accepts at this head, an `open` row
  is one it refuses and whose missing half the reader names, and no part carries
  a recut row as its `checked_by` without that part's own `enter` row (Record);
* a second run writes nothing, and a run cut off after one part leaves nothing
  half written or withdrawn for the next run (Twice);
* a review the tool cannot read is held and named, and nothing is written for
  that part (Unreadable).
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
RECORD = ROOT / "docs" / "traceability" / "recount-recut.json"
REVIEWS = REGISTRY.parent / "reviews"
MARK = "recut:"


def load():
    return json.loads(RECORD.read_text(encoding="utf-8"))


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
    def test_every_entry_stands_and_every_open_row_is_the_readers_reason(self):
        registry = tr.load_registry(REGISTRY)["entries"]
        record = load()["parts"]
        reviewed = REGISTRY.parent / "reviews"
        for part_id, row in record.items():
            at_id, _, index = part_id.partition("#")
            part = registry[at_id]["parts"][int(index) - 1]
            state = state_of(part, at_id, int(index), reviewed)
            if row["after"] == "enter":
                if part.get("receipt") is not None:
                    # a part a receipt shows is answered by the receipt, not by
                    # the row: MRG-1#3 is void whatever its row says
                    self.assertIn(state, (tr.VOID, tr.RECEIPT),
                                  "%s carries a receipt and the report answers %r"
                                  % (part_id, state))
                    continue
                self.assertEqual(state, tr.CHECKED,
                                 "%s is recorded as entered and the report does "
                                 "not accept it" % part_id)
            else:
                self.assertNotEqual(state, tr.CHECKED,
                                    "%s is recorded as open and the report "
                                    "accepts it" % part_id)
                self.assertTrue(str(row.get("why") or "").strip(),
                                "%s is open and the record names no missing half"
                                % part_id)
        for part_id, at_id, index, part in parts_of(registry):
            checked_by = part.get("checked_by") or {}
            review = Path(str(checked_by.get("review") or "")).name
            if review.startswith("recut-"):
                self.assertIn(part_id, record,
                              "%s carries a recut row the record does not name"
                              % part_id)
                self.assertEqual(record[part_id]["after"], "enter",
                                 "%s carries a recut row its own record refuses"
                                 % part_id)
            if part_id in record and record[part_id]["after"] == "open":
                self.assertFalse(part.get("checked_by"),
                                 "%s is open and a checked_by still stands"
                                 % part_id)


class Twice(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="recut-"))
        self.reviews = self.folder / "reviews"
        shutil.copytree(REVIEWS, self.reviews)
        self.registry = self.folder / "at-registry.json"
        self.record = load()
        # the register before this run: no entry and no note of the recut
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))
        for part_id in self.record["parts"]:
            at_id, _, index = part_id.partition("#")
            part = data["entries"][at_id]["parts"][int(index) - 1]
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

    def test_a_second_run_writes_nothing_and_a_crash_leaves_no_half_entry(self):
        entries = sum(1 for row in self.record["parts"].values()
                      if row["after"] == "enter")
        first = recount_o52.apply(self.record, self.registry, ROOT, self.reviews)
        self.assertEqual(first["written"], entries)
        self.assertEqual(first["held"], [])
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

    def test_an_open_row_takes_the_older_entry_out(self):
        """A part the recut refuses cannot keep the entry an earlier pass made."""
        data = json.loads(self.registry.read_text(encoding="utf-8"))
        part_id = next(part for part, row in self.record["parts"].items()
                       if row["after"] == "open")
        at_id, _, index = part_id.partition("#")
        part = data["entries"][at_id]["parts"][int(index) - 1]
        part["checked_by"] = {"review": "audit-ja10.md", "row": "audit-ja10.md:1",
                              "words": "an older row", "test_hash": ["x"]}
        self.registry.write_text(json.dumps(data), encoding="utf-8")
        answer = recount_o52.apply(self.record, self.registry, ROOT, self.reviews)
        after = json.loads(self.registry.read_text(encoding="utf-8"))
        taken = after["entries"][at_id]["parts"][int(index) - 1]
        self.assertNotIn("checked_by", taken, "%s kept an entry the recut refused"
                         % part_id)
        self.assertIn(MARK, str(taken.get("note") or ""))
        self.assertGreaterEqual(answer["open"], 1)


class Unreadable(unittest.TestCase):
    def test_a_review_that_cannot_be_read_is_held_and_named(self):
        folder = Path(tempfile.mkdtemp(prefix="recut-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        reviews = folder / "reviews"
        reviews.mkdir()
        registry = folder / "at-registry.json"
        shutil.copy(REGISTRY, registry)
        before = json.loads(registry.read_text(encoding="utf-8"))
        part = before["entries"]["AB-1"]["parts"][0]
        was = part.get("checked_by")
        record = {"mark": MARK, "parts": {"AB-1#1": {
            "after": "enter", "review": "docs/traceability/reviews/no-such.md",
            "row": "the row at no-such.md:1", "base": "3c3dff9b"}}}
        answer = recount_o52.apply(record, registry, ROOT, reviews)
        self.assertEqual(answer["held"], ["AB-1#1"])
        self.assertIn("no-such.md", answer["why"]["AB-1#1"])
        self.assertEqual(answer["written"], 0)
        after = json.loads(registry.read_text(encoding="utf-8"))
        self.assertEqual(after["entries"]["AB-1"]["parts"][0].get("checked_by"), was)


if __name__ == "__main__":
    unittest.main()
