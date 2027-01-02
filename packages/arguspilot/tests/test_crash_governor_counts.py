#!/usr/bin/env python3
"""LED-4#5: count the writes the far side took, never the value it shows now.

The clause (plan R24; `docs/traceability/at-registry.json`, parts LED-4#5,
LED-4#8): *after the restart one remote object and one completed row exist*. A
current value cannot show that. A status reads the same whether it was moved
once or twice, a field holds the same text either way, a plan's version token is
just the last one, and a branch head is one sha — so each of these four kinds is
read here by the counter the platform itself keeps: the ticket's **revision**,
the field's **version**, the plan's version token and the platform's own write
log for a branch. The key's own note (a comment the writer posts for a field or
a status write) is counted the same way: one, never two.

The crash is the kit's: a killed writer's residue (intent, attempt, object, no
receipt) and the shipped tick's settle as the restart. The residue's write goes
through the **governor's gate** (the kit hands `governor.tracker`, which is the
gated adapter), so a governor that calls the platform twice for one write is
counted twice here instead of hidden behind a value.

`push` is the case an absent answer cannot pass: its row's content rule cannot
confirm it (`core/remote_writes.py:805` hashes the body with the key line, the
code host hashes the head), so the node asserts the **entry is there** with its
own state and that the branch did not move — an entry the sweep never made is
this node's red, never a satisfied `sent is False`.

Run: python -m unittest test_crash_governor_counts -v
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
import remote_writes  # noqa: E402

#: The four kinds the platform counts for us, and the object each one lands in.
COUNTED = ("field_write", "plan_publish", "push", "status_write")

#: The kinds whose key is carried by a note comment the writer posts itself
#: (`core/remote_writes.py::_ensure_note`), once and never twice.
NOTED = ("field_write", "status_write")

#: The ticket's own starting revision in the doubled tracker (`StrictTracker`).
SEED = int(adapter_doubles.StrictTracker().tickets[adapter_doubles.TICKET].revision)


class Counts(unittest.TestCase):
    """One world, four residues, and the far side's own arithmetic."""

    def world(self):
        world = kit.World()
        self.addCleanup(world.close)
        return world

    # -- the far side's own counters --------------------------------------
    def counter(self, world, kind):
        """What the platform states it took for one kind: a count, not a value."""
        world.tracker.reload()
        ticket = adapter_doubles.TICKET
        if kind == "status_write":
            return {"revision": int(world.tracker.tickets[ticket].revision)}
        if kind == "field_write":
            held = world.tracker.fields.get((ticket, "assignment")) or {}
            return {"version": int(held.get("version") or 0)}
        if kind == "plan_publish":
            return {"version": str(world.tracker.plans[ticket].version),
                    "writes": int(world.tracker._plan_writes)}
        if kind == "push":
            state = world.host_state()
            ours = [one for one in state.calls
                    if one[0] != "GET" and "git/refs" in str(one[1])]
            branch = kit.key_for("push")[len(remote_writes.PUSH_KEY):]
            return {"writes": len(ours),
                    "head": str(state.branches.get(branch) or "")}
        raise LookupError(kind)

    def notes(self, world, key):
        """The comments the far side holds under one intent key: the note count."""
        return [row for row in world.tracker_rows() if row.get("key") == key]

    def entry(self, settled, key, kind):
        """The settle's own entry for one key; an absent one is a failure.

        `settled` is the kit's accumulation — `{key: entry}` over every tick —
        so an empty answer is `{}` here, never a body a `.get` can satisfy.
        """
        found = settled.get(key)
        self.assertIsNotNone(
            found, "the shipped tick's settle made no entry for the %r kind "
                   "(%r): the keys it closed are %r"
                   % (kind, key, sorted(settled)))
        return found

    # -- the nodes --------------------------------------------------------
    def test_each_counted_kind_is_written_once_and_the_settle_adds_nothing(self):
        world = self.world()
        made = world.prepare(COUNTED)
        world.tracker.reload()
        before = {kind: self.counter(world, kind) for kind in COUNTED}
        # the id the platform's own answer gives each object, before the crash
        ids = {kind: getattr(world.tracker.keys.get(made[kind]["key"]),
                             "remote_id", None) for kind in COUNTED}
        # the residue is one write of each kind, by the platform's own count
        self.assertEqual(before["status_write"]["revision"], SEED + 1, before)
        self.assertEqual(before["field_write"]["version"], 1, before)
        self.assertEqual(before["push"]["writes"], 1, before)
        settled, reports = world.settle_by_ticks(tries=1)
        self.assertEqual(reports[-1]["returncode"], 0,
                         reports[-1]["stderr"][-1500:])
        after = {kind: self.counter(world, kind) for kind in COUNTED}
        for kind in COUNTED:
            with self.subTest(kind=kind):
                one = made[kind]
                self.assertEqual(after[kind], before[kind],
                                 "the restart wrote the %r kind again: the far "
                                 "side counted %r before and %r after"
                                 % (kind, before[kind], after[kind]))
                entry = self.entry(settled, one["key"], kind)
                self.assertFalse(entry.get("sent"),
                                 "the settle sent the %r write again: %s"
                                 % (kind, entry))
                intent = world.intent_of(one["key"])
                self.assertEqual(
                    len(world.rows("SELECT * FROM remote_write_intents WHERE "
                                   "key=?", (one["key"],))), 1,
                    "a second intent row stands for one %r key" % (kind,))
                if kind in NOTED:
                    notes = self.notes(world, one["key"])
                    self.assertEqual(len(notes), 1,
                                     "the %r write's key is carried by %d note "
                                     "comment(s), not one: %r"
                                     % (kind, len(notes), notes))
                if kind == "push":
                    self.assertEqual(intent["state"], "OUTCOME_UNKNOWN",
                                     "the push's row ended somewhere this node "
                                     "does not know: %s" % (intent,))
                    self.assertNotEqual(entry.get("state"), None,
                                        "the sweep named the push without a "
                                        "state: %s" % (entry,))
                    continue
                self.assertEqual(intent["state"], "CONFIRMED",
                                 "the %r row is %r, not settled: %s"
                                 % (kind, intent["state"], entry))
                result = world.result_of(one["intent"])
                self.assertEqual(result["outcome"], "LANDED", result)
                self.assertIsNotNone(result["confirmed_at"],
                                     "the %r row was not completed: %s"
                                     % (kind, result))
                # the row names the object the platform answered for the key
                self.assertEqual(result["remote_id"], ids[kind],
                                 "the %r row names %r and the platform's own "
                                 "answer for the key was %r"
                                 % (kind, result["remote_id"], ids[kind]))
                objects = world.object_of(kind, one["key"])
                self.assertEqual(len(objects), 1, objects)

    def test_a_push_whose_entry_the_sweep_never_made_is_not_a_pass(self):
        """`push`: the entry must be there, with its own state, and no second head.

        The row cannot be confirmed (the product's content rule hashes the body
        with its key line; the host hashes the head), so the node holds the two
        facts a crash must not break and names the third: the sweep has to have
        looked at this key, and the node says which state it left. Skipping the
        push in the sweep leaves no entry, and `entry` fails on that, not on an
        empty `.get` that `sent is False` would satisfy.
        """
        world = self.world()
        made = world.prepare(["push"])
        one = made["push"]
        before = self.counter(world, "push")
        self.assertEqual(before["writes"], 1, before)
        settled, reports = world.settle_by_ticks(tries=1)
        self.assertEqual(reports[-1]["returncode"], 0,
                         reports[-1]["stderr"][-1500:])
        entry = self.entry(settled, one["key"], "push")
        self.assertNotEqual(entry.get("state"), None,
                            "the sweep named the push without a state: %s"
                            % (entry,))
        self.assertEqual(entry.get("state"), "OUTCOME_UNKNOWN",
                         "the push's row ended somewhere this node does not "
                         "know: %s" % (entry,))
        self.assertFalse(entry.get("sent"),
                         "the restart pushed the branch again: %s" % (entry,))
        after = self.counter(world, "push")
        self.assertEqual(after, before,
                         "the restart wrote the branch again: %r, %r"
                         % (before, after))
        intent = world.intent_of(one["key"])
        self.assertEqual(intent["kind"], "push", intent)
        self.assertEqual(
            len(world.rows("SELECT * FROM remote_write_intents WHERE key=?",
                           (one["key"],))), 1,
            "a second intent row stands for one push")


if __name__ == "__main__":
    unittest.main()
