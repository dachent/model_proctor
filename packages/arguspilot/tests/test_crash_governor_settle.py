#!/usr/bin/env python3
"""LED-4#8, LED-4#3: after a crash, the shipped tick settles every kind.

The clause (plan R24; `docs/traceability/at-registry.json`, parts LED-4#8,
LED-4#3, LED-2#5): *after each kind of remote write … after the restart one
remote object and one completed row exist, and a landed batch is attributed.*
The readers' objections to the nodes this replaces were that the test chose the
adapter and called `reconcile` itself, and that the tick's sweep could drop a
whole kind (a `pr_merge` filtered out of `gov/wiring.settle_writes`) with every
named node still green.

Here nothing calls `reconcile`: the settle is the shipped command
(`gov/tick.py --config … --once`) in a child process of its own, over the file
tracker and the file code host the doubles keep (`test_crash_governor_kit`), and
the intents are the ones a killed writer leaves — intent, attempt, object, and no
receipt. The kinds are the product's own list, written out in
`test_crash_governor_writes.KINDS` and compared there in both directions; this
file takes every kind but `custody_export`, which the governor holds no adapter
for (the separately open part LED-2#6), and `push`, whose row the product's own
content rule cannot confirm (named in the report; the node still holds it to the
two facts a crash must not break: one object, nothing sent twice).

Run: python -m unittest test_crash_governor_settle -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _path in (_HERE,):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_crash_governor_kit as kit  # noqa: E402
import test_crash_governor_writes as writes  # noqa: E402

import remote_writes  # noqa: E402

#: The kinds this node settles through the shipped tick: the product's list,
#: less the two whose settle cannot be shown here (`custody_export`: no adapter
#: in the governor; `push`: the product's own content rule, named in the report).
SETTLED = tuple(kind for kind in writes.KINDS
                if kind not in ("custody_export", "push"))
#: The kinds whose row must name the platform's own object id, and the object the
#: far side holds that id as. A comment is its own id; a pull request is its
#: number; an approval is the check run the bar posts.
NAMED = ("anchor_post", "approval", "comment", "page", "pr_merge", "pr_open",
         "prompt")


class EveryKind(unittest.TestCase):
    """One world, eleven killed writers' residues, and the command's own ticks."""

    def world(self):
        world = kit.World()
        self.addCleanup(world.close)
        return world

    def test_every_kind_a_crash_leaves_is_settled_by_the_restart(self):
        world = self.world()
        made = world.prepare(SETTLED)
        self.assertEqual(sorted(made), sorted(SETTLED),
                         "a kind's residue was not made")
        settled, reports = world.settle_by_ticks()
        for note in reports:
            self.assertEqual(note["returncode"], 0,
                             "a restart tick did not finish: %s"
                             % (note["stderr"][-1500:],))
        for kind in SETTLED:
            with self.subTest(kind=kind):
                one = made[kind]
                entry = settled.get(one["key"])
                self.assertIsNotNone(
                    entry, "the shipped tick did not settle the %r kind (%r): "
                           "the closed kinds are %r"
                           % (kind, one["key"], sorted(settled)))
                self.assertEqual(entry.get("state"), "CONFIRMED", entry)
                self.assertEqual(entry.get("outcome"), "LANDED", entry)
                self.assertFalse(entry.get("sent"),
                                 "the settle wrote the write again: %s" % (entry,))
                intent = world.intent_of(one["key"])
                self.assertEqual(intent["kind"], kind, intent)
                self.assertEqual(intent["state"], "CONFIRMED", intent)
                self.assertEqual(
                    len(world.rows("SELECT * FROM remote_write_intents WHERE "
                                   "key=?", (one["key"],))), 1,
                    "a second intent row stands for one key")
                result = world.result_of(one["intent"])
                self.assertEqual(result["outcome"], "LANDED", result)
                self.assertIsNotNone(result["confirmed_at"],
                                     "the row was not completed: %s" % (result,))
                objects = world.object_of(kind, one["key"])
                self.assertEqual(len(objects), 1,
                                 "the far side holds %d object(s) for one key: "
                                 "%r" % (len(objects), objects))
                if kind in NAMED:
                    self.assertEqual(result["remote_id"], objects[0],
                                     "the completed row names %r and the far "
                                     "side holds %r"
                                     % (result["remote_id"], objects[0]))

    def test_the_landed_batch_merge_is_attributed_to_its_pull_request(self):
        world = self.world()
        made = world.prepare(["pr_merge"])
        settled, reports = world.settle_by_ticks()
        self.assertEqual(reports[-1]["returncode"], 0,
                         reports[-1]["stderr"][-1500:])
        one = made["pr_merge"]
        entry = settled.get(one["key"]) or {}
        self.assertEqual(entry.get("state"), "CONFIRMED", entry)
        result = world.result_of(one["intent"])
        objects = world.object_of("pr_merge", one["key"])
        self.assertEqual(objects, [one["target"]],
                         "the pull request the batch was merged into: %r"
                         % (objects,))
        self.assertEqual(world.pull_request_state(one["target"]), "merged",
                         "the far side does not state the merge")
        self.assertEqual(result["remote_id"], one["target"],
                         "the merge is attributed to %r, not to the pull request "
                         "the batch landed in (%r)" % (result["remote_id"],
                                                       one["target"]))

    def test_a_kind_the_content_rule_cannot_confirm_is_held_and_not_written(self):
        """`push`: the row is in doubt, and the crash still wrote nothing twice.

        `RemoteWriter.begin` hashes the body **with the key line**
        (`core/remote_writes.py:805`) for every kind but a field write and an
        approval, while the code host hashes the head a branch stands at
        (`packages/arguspilot/bar/hosts.py:1283`): the two can never agree, so a
        push's row cannot be confirmed. Nothing in this build sends a push, so no
        shipped path is behind this; the node holds the two facts the clause
        needs — one object, and no second write from the restart.
        """
        world = self.world()
        made = world.prepare(["push"])
        one = made["push"]
        before = world.object_of("push", one["key"])
        self.assertEqual(len(before), 1, before)
        settled, reports = world.settle_by_ticks(tries=2)
        self.assertEqual(reports[-1]["returncode"], 0,
                         reports[-1]["stderr"][-1500:])
        entry = settled.get(one["key"]) or {}
        self.assertFalse(entry.get("sent"),
                         "the restart wrote the branch again: %s" % (entry,))
        self.assertEqual(world.object_of("push", one["key"]), before,
                         "the restart moved the branch")
        self.assertNotEqual(entry.get("state"), "NOT_FOUND", entry)


if __name__ == "__main__":
    unittest.main()
