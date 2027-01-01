#!/usr/bin/env python3
"""LED-2 and LED-4 at the shipped command: the governor killed inside its write.

The clause (plan R24; `docs/traceability/at-registry.json`, parts LED-2#1,
LED-2#5, LED-4#3, LED-4#4, LED-4#5, LED-4#7): *the governor is killed after each
kind of remote write and before its result row: after the restart one remote
object and one completed row exist.* The nodes this replaces were answered "the
killed process is a fixture calling the send", "the kill point is a replacement
for the governor's send sequence", "the all-kinds loop takes its list from the
product". Here:

* the child is `gov/tick.py --config <file> --once` (the shipped command, its
  argv from `core/py_start.py`) with the `fake` family over the **file** tracker
  and the **file** code host, so the doubles survive the kill (`test_crash_
  governor_kit`);
* the kill is `os.kill` on the pid the child recorded for itself, aimed at the
  window the platform itself opens — the object is saved, the reply is held, the
  ledger's row is the claim's `OUTCOME_UNKNOWN` placeholder;
* the restart is a second run of the same command on the same state, and the
  settle is the shipped `gov/wiring.settle_writes` inside its dispatch;
* the objects are counted on the far side, one id per write, and the completed
  row must name the object that is there.

The kinds written out here (`KINDS`) are the product's own list, and they are
compared with it in both directions: a kind added to the vocabulary fails the
node, and a kind this file leaves out fails it too.

Run: python -m unittest test_crash_governor_writes -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _path in (_HERE,):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_kit as kit  # noqa: E402

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import remote_writes  # noqa: E402
import state_schema  # noqa: E402

#: The frozen vocabulary of remote writes, written out: the product's own list
#: (`core/state_schema.REMOTE_WRITE_KINDS`, one row of `remote_writes.KIND_TABLE`
#: each). A kind the product gains fails `test_the_kinds_...` until it is named
#: here, and a kind named here that the product no longer has fails it too.
KINDS = (
    "anchor_post",
    "approval",
    "comment",
    "custody_export",
    "field_write",
    "page",
    "plan_publish",
    "pr_merge",
    "pr_open",
    "prompt",
    "push",
    "status_write",
)

#: The kinds this file kills the governor inside, and the shipped path that
#: writes each of them: a condition's page (`gov/pages.page` -> the writer) and
#: the owner directive's write-back (`gov/directive_writeback` -> the writer).
#: The other ten have no producer inside the tick at this head; `test_crash_
#: governor_settle` takes them on the settle side, and the report names them.
DRIVEN = {"page": "gov/pages.py:page", "comment": "gov/directive_writeback.py:_one"}


class Crash(unittest.TestCase):
    """One world, one kill, one restart: the parts read from the far side."""

    def world(self, **over):
        world = kit.World(**over)
        self.addCleanup(world.close)
        return world

    def page_killed(self, world):
        """The shipped page write, killed between the object and the receipt."""
        world.change_release()
        world.arm_hold()
        return world.kill_after_a_write(why="the page write")

    def assert_one_object_one_row(self, world, crash, kind, swept=True):
        """After the restart: one object, one completed row, nothing twice.

        `swept` says which of the two shipped recoveries is the one this kind's
        own path takes: the tick's settle sweep (`gov/wiring.settle_writes`) for
        a page, or — for the owner directive — the write-back's own send, whose
        `begin` finds the stored attempt in `WRITTEN` and settles it from the
        lookup before anything is posted again (`remote_writes.send`, mode
        "doubt"). Both are the product's, and both must leave the same two facts.
        """
        key, intent_id = crash["key"], crash["intent_id"]
        note = world.restart_and_settle()
        self.assertEqual(note["returncode"], 0,
                         "the restart tick did not finish: %s"
                         % (note["stderr"][-1500:],))
        settled = world.settled_writes(note["report"])
        entries = [one for one in settled.get("settled") or ()
                   if one.get("key") == key]
        if swept:
            self.assertEqual(settled.get("state"), "swept",
                             "the restart's tick did not sweep: %s" % (settled,))
            self.assertEqual(len(entries), 1,
                             "the restart did not settle this key: %s"
                             % (settled,))
            entry = entries[0]
            self.assertEqual(entry.get("state"), "CONFIRMED", entry)
            self.assertEqual(entry.get("outcome"), "LANDED", entry)
            self.assertFalse(entry.get("sent"),
                             "the restart sent the write again: %s" % (entry,))
        else:
            self.assertEqual(entries, [],
                             "the settle sweep reached a key its own path had "
                             "already settled: %s" % (settled,))
        intent = world.intent_of(key)
        self.assertEqual(intent["kind"], kind,
                         "the killed write was not the %r kind" % (kind,))
        self.assertEqual(intent["state"], "CONFIRMED", intent)
        self.assertEqual(len(world.rows("SELECT * FROM remote_write_intents "
                                        "WHERE key=?", (key,))), 1,
                         "a second intent row stands for one key")
        result = world.result_of(intent_id)
        self.assertEqual(result["outcome"], "LANDED", result)
        self.assertIsNotNone(result["confirmed_at"],
                             "the row was not completed: %s" % (result,))
        objects = world.objects(key)
        self.assertEqual(len(objects), 1,
                         "the far side holds %d objects under one key: %r"
                         % (len(objects), objects))
        self.assertEqual(objects, crash["object_ids"],
                         "the restart did not settle the object the kill left: "
                         "%r, not %r" % (objects, crash["object_ids"]))
        self.assertEqual(result["remote_id"], objects[0],
                         "the completed row names %r, and the far side holds %r"
                         % (result["remote_id"], objects[0]))
        return note, result

    # -- LED-2#1, LED-4#3, LED-4#5, LED-4#7 ------------------------------
    def test_the_page_killed_before_its_receipt_is_one_object_and_one_row(self):
        world = self.world()
        crash = self.page_killed(world)
        # the kill is between the two facts, by the store's own words
        self.assertEqual(crash["state_at_kill"], "WRITTEN", crash)
        receipt = crash["receipt_at_kill"]
        self.assertEqual(receipt.get("outcome"), "OUTCOME_UNKNOWN",
                         "the killed write already had a verdict: %s" % (receipt,))
        self.assertIsNone(receipt.get("confirmed_at"),
                          "the receipt was written before the kill: %s"
                          % (receipt,))
        self.assertIsNone(receipt.get("written_at"),
                          "the return mark was written before the kill: %s"
                          % (receipt,))
        self.assertEqual(len(crash["object_at_kill"]), 1,
                         "the object the platform holds at the kill: %r"
                         % (crash["object_at_kill"],))
        self.assertNotEqual(crash["killed"]["returncode"], 0,
                            "the child was not killed: %s" % (crash["killed"],))
        crash["object_ids"] = [row["id"] for row in crash["object_at_kill"]]
        self.assert_one_object_one_row(world, crash, "page")

    # -- LED-4#4: "before its result row", for a second kind --------------
    def test_the_directive_write_back_killed_before_its_receipt_is_one_row(self):
        """The owner's directive, written back by the tick, killed in the write.

        The second kind the tick itself writes: `gov/directive_writeback._one`
        sends one comment under `bvh:directive:<id>` through the same writer.
        The owner's line is held by the platform (a comment of the owner's
        account, its whole body one act), the first tick records it, and the
        second tick's write is where the kill is aimed.
        """
        owner = "acct-owner"
        # the project's tracker is a platform whose comments carry an id the
        # owner channel can name (jira/github/bitbucket); the family is still the
        # fake one — this is the project's own word, not the adapter's
        world = self.world(project_owner=owner, tracker_kind="jira")
        ticket = adapter_doubles.TICKET
        world.owner_comment("DIRECTIVE %s: write the fixture's words back "
                            "before any start" % ticket, author=owner,
                            comment_id="7")
        first = world.tick_once()
        self.assertEqual(first["returncode"], 0,
                         "the recording tick did not finish: %s"
                         % (first["stderr"][-1500:],))
        world.arm_hold()
        crash = world.kill_after_a_write(why="the directive write-back",
                                         kind="comment")
        self.assertEqual(crash["state_at_kill"], "WRITTEN", crash)
        receipt = crash["receipt_at_kill"]
        self.assertEqual(receipt.get("outcome"), "OUTCOME_UNKNOWN", receipt)
        self.assertIsNone(receipt.get("confirmed_at"),
                          "the receipt was written before the kill: %s"
                          % (receipt,))
        self.assertEqual(len(crash["object_at_kill"]), 1,
                         "the platform's object at the kill: %r"
                         % (crash["object_at_kill"],))
        crash["object_ids"] = [row["id"] for row in crash["object_at_kill"]]
        _note, result = self.assert_one_object_one_row(world, crash, "comment",
                                                      swept=False)
        # the write-back's own mark names the object the far side holds, and it
        # names it once: the directive is not written back a second time
        marks = world.rows("SELECT id, written_back_at, written_back_comment_id "
                           "FROM directives")
        self.assertEqual(len(marks), 1, marks)
        self.assertIsNotNone(marks[0]["written_back_at"],
                             "the directive's write-back was not marked: %s"
                             % (marks[0],))
        self.assertEqual(marks[0]["written_back_comment_id"], result["remote_id"],
                         "the mark names another object than the row: %r, %r"
                         % (marks[0]["written_back_comment_id"],
                            result["remote_id"]))
        again = world.tick_once()
        self.assertEqual(again["returncode"], 0, again["stderr"][-1500:])
        self.assertEqual(world.objects(crash["key"]), crash["object_ids"],
                         "the next tick wrote the directive back again")
        self.assertEqual(
            len(world.rows("SELECT * FROM remote_write_intents WHERE key=?",
                           (crash["key"],))), 1,
            "the next tick began a second intent for one directive")

    # -- nothing twice, nothing withdrawn --------------------------------
    def test_a_second_tick_writes_nothing_and_withdraws_nothing(self):
        world = self.world()
        crash = self.page_killed(world)
        crash["object_ids"] = [row["id"] for row in crash["object_at_kill"]]
        _note, landed = self.assert_one_object_one_row(world, crash, "page")
        key = crash["key"]
        again = world.tick_once()
        self.assertEqual(again["returncode"], 0,
                         "the second tick did not finish: %s"
                         % (again["stderr"][-1500:],))
        settled = world.settled_writes(again["report"])
        self.assertNotIn(key, [one.get("key") for one in
                               settled.get("settled") or ()],
                         "a settled row was looked at twice: %s" % (settled,))
        self.assertEqual(world.objects(key), crash["object_ids"],
                         "the second tick wrote the write again")
        result = world.result_of(crash["intent_id"])
        self.assertEqual(result["outcome"], "LANDED",
                         "the second tick withdrew the landing: %s" % (result,))
        self.assertEqual(result["confirmed_at"], landed["confirmed_at"],
                         "the second tick moved the completion: %s" % (result,))
        self.assertEqual(result["remote_id"], crash["object_ids"][0], result)
        self.assertEqual(world.intent_of(key)["state"], "CONFIRMED", result)


class TheKinds(unittest.TestCase):
    """The list of kinds this node answers for, against the product's own list."""

    def test_the_kinds_written_out_are_the_product_s_own_in_both_directions(self):
        product = set(remote_writes.KIND_TABLE)
        frozen = set(state_schema.REMOTE_WRITE_KINDS)
        self.assertEqual(frozen, product,
                         "the vocabulary and the one table disagree: %r"
                         % (sorted(frozen ^ product),))
        missing_here = sorted(product - set(KINDS))
        self.assertEqual(missing_here, [],
                         "the product writes kind(s) %r this node does not name"
                         % (missing_here,))
        extra_here = sorted(set(KINDS) - product)
        self.assertEqual(extra_here, [],
                         "this node names kind(s) %r the product does not write"
                         % (extra_here,))
        self.assertEqual(len(KINDS), len(set(KINDS)), "a kind is named twice")

    def test_every_kind_this_file_drives_is_a_kind_the_product_writes(self):
        self.assertEqual(sorted(set(DRIVEN) - set(KINDS)), [],
                         "a driven kind is not in the product's list")
        nodes = [name for name in dir(Crash)
                 if name.startswith("test_")]
        self.assertEqual(len(nodes), len(set(nodes)))
        self.assertIn("page", DRIVEN, "the page's write is the fixture's first case")
        self.assertIn("gov/pages.py", DRIVEN["page"])


if __name__ == "__main__":
    unittest.main()
