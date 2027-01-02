#!/usr/bin/env python3
"""LED-4#5 (its ceiling on LED-2#1 and LED-4#3): one object for one intent.

The clause (plan R24): *the governor is killed after each kind of remote write
and before its result row: after the restart one remote object and one
completed row exist.* The five kinds `test_crash_governor_table` finds a shipped
producer for are killed by `test_crash_governor_producers`'s own drivers, in the
product's own window (the far side has saved the object and holds its reply), and
this node counts **the objects the far side holds for the intent's key**: exactly
one at the kill, exactly one after the restart, and the completed row names it.

Why it is its own node: a list that only has to be non-empty and unchanged after
the restart is satisfied by three objects as well as by one. The reader doubled
the approval's own send and the producers' node stayed green. Here a second
object for one key is the failure, whatever the row says.

Run: python -m unittest test_crash_governor_one_object -v
"""
import json
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, _PKG / "gov", _PKG / "bar", _REPO / "core"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_kit as kit  # noqa: E402
import test_crash_governor_producers as producers  # noqa: E402

#: The check each of the bar's two writes posts, by the platform's own name.
CHECK_NAMES = producers.CHECK_NAMES

#: The slot the doubled tracker answers an object under, for the one kind whose
#: object it does not id with the object's own id (a plan).
SLOTS = {"plan_publish": "plan-"}


def quiet(read, seconds=1.0):
    """The far side's answer once it has stopped moving: one stable count.

    The kill is aimed at "the object stands and the reply is held", and the
    platform's hold is seconds long; a write that landed twice lands its second
    object inside the first few milliseconds of it. Reading the count only when
    it has been unchanged for `seconds` reads what that write left, never a
    count caught between the two.
    """
    last, since = None, time.monotonic()
    while True:
        here = len(read())
        moment = time.monotonic()
        if here != last:
            last, since = here, moment
        elif moment - since >= seconds:
            return read()
        time.sleep(0.05)


class One(unittest.TestCase):
    """One kill per produced kind; one object and one row naming it."""

    def objects(self, world, kind, key):
        """The far side's own objects for one key, each by its own id.

        A comment's id, a plan's locator and version, an approval's check (its
        summary carries the key), the findings list's check (its title carries
        it). Nothing here reads the intent key as an object.
        """
        if kind == "approval":
            return [str(one["id"]) for one in world.checks(CHECK_NAMES[kind])
                    if key in str((one.get("output") or {}).get("summary") or "")]
        if kind == "status_write":
            return [str(one["id"]) for one in world.checks(CHECK_NAMES[kind])
                    if key in str((one.get("output") or {}).get("title") or "")]
        if kind == "plan_publish":
            return list(world.object_of("plan_publish", key))
        return [row["id"] for row in world.tracker_rows()
                if row.get("key") == key]

    def killed(self, helper, kind):
        """One killed write of one kind, in the producers' own world and window.

        The bar's two writes are killed by the producers' own `kill_on_the_host`,
        with a quiet object reader (the far side has stopped taking objects for
        the key); the other three by the producers' own drivers verbatim.
        """
        if kind in CHECK_NAMES:
            world = producers.BarWorld(findings=2 if kind == "status_write"
                                       else 0)
            self.addCleanup(world.close)
            if kind == "status_write":
                world.seed_findings(2)
            world.prepare_lane()
            world.arm_host()
            name = CHECK_NAMES[kind]
            crash = producers.Producers.kill_on_the_host(
                helper, world, kind,
                lambda: quiet(lambda: world.checks(name)))
            crash["objects"] = [str(one["id"]) for one in world.checks(name)]
            return world, crash
        world, crash = getattr(helper, "killed_" + kind)()
        self.addCleanup(world.close)
        return world, crash

    def test_each_produced_kind_is_one_object_at_the_kill_and_after(self):
        # the producers' own drivers, on one instance of theirs: this node owns
        # the assertions and adds its own cleanups, so nothing of that node runs
        helper = producers.Producers(
            "test_each_produced_kind_is_one_object_and_one_row_after_the_restart")
        for kind in producers.KINDS:
            with self.subTest(kind=kind):
                world, crash = self.killed(helper, kind)
                self.addCleanup(world.close)
                key = crash["key"]
                self.assertEqual(crash["state_at_kill"], "WRITTEN", crash)
                at_kill = self.objects(world, kind, key)
                self.assertEqual(
                    len(at_kill), 1,
                    "the far side holds %d objects for the killed %r write: %r"
                    % (len(at_kill), kind, at_kill))
                note = world.tick_once()       # the restart, the shipped command
                self.assertEqual(note["returncode"], 0,
                                 "the restart did not finish: %s"
                                 % (note["stderr"][-1500:],))
                after = self.objects(world, kind, key)
                self.assertEqual(
                    len(after), 1,
                    "the restart left %d objects for the %r write: %r"
                    % (len(after), kind, after))
                self.assertEqual(after, at_kill,
                                 "the restart wrote another object for the %r "
                                 "key: %r" % (kind, after))
                result = world.result_of(crash["intent_id"])
                self.assertEqual(str(result["outcome"]).upper(), "LANDED", result)
                self.assertIsNotNone(result["confirmed_at"], result)
                named = str(result["remote_id"] or "")
                self.assertTrue(named,
                                "the completed %r row names no object: %r"
                                % (kind, result))
                if kind in ("comment", "page", "approval", "status_write"):
                    # the platform ids these objects itself (a comment's id, a
                    # check's id): the row names the one that stands
                    self.assertEqual(named, str(at_kill[0]),
                                     "the completed %r row names %r, not the "
                                     "object the far side holds (%r)"
                                     % (kind, named, at_kill[0]))
                else:
                    # a plan is an object the tracker answers under a slot of its
                    # own (`plan-`); the row names that slot, and exactly one
                    # plan stands in it
                    self.assertTrue(
                        named.startswith(SLOTS[kind]),
                        "the completed %r row names %r, which is not the object "
                        "under its key" % (kind, named))


if __name__ == "__main__":
    unittest.main()
