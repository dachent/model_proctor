#!/usr/bin/env python3
"""page-settle (WIRE-E 1): a page whose reply was never read settles by itself.

LED-4: a page written just before a kill leaves its intent `WRITTEN`; when the
condition is gone by the time the governor comes back, nothing asks for that key
again and the row would stay open for ever. `wiring.settle_writes` is its caller
and `RemoteWriter.reconcile` the function, so the tick looks the key up in the
tracker and settles the row.

Two things this file holds:

* **the tick says why a row stayed open.** The settle answer maps the writer's
  own `WriteOutcome` (`intent`, `result`, `sent`, `why`) into the tick's body.
  On the base it read three attributes that do not exist (`ok`, `state`,
  `detail`), so every entry was `ok: false, state: null, detail: ""` and the one
  fact that matters — the dead holder's remote-write lease (STO-2, 60 s) still
  stands — could not be read from any tick record.
* **the row settles once the lease has ended**, with no second write and no
  second comment, within one tick: the rule is the lease's end, and the four
  immediate ticks in the mission's `page-settle` state cannot be the bound.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_settle.py" -v
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import clock  # noqa: E402
import interfaces as ifc  # noqa: E402
import pages  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET
REPO = gov_kit.TARGET["repo"]
DEAD = ifc.ProcessIdentity(pid=999999, created_at="134427200000000000")


class PageSettle(GovCase):
    """A page left open by a kill, and the lease that ends its doubt."""

    def _page_left_open(self, governor, lease_ends_in=60, who=None):
        """The rows a kill inside a page's write leaves, made by the shipped path.

        A second writer stands in for the process that was killed (the default
        `DEAD`) or, with `who`, for a holder that is still alive: it makes the
        intent, marks the attempt (`begin` + `claim`, which is what the write
        does before the call), takes the one remote-write lease with its own
        owner id and the recorded process, and posts the page — so the comment
        is in the tracker and the reply was never read.
        """
        import remote_writes
        whom = who or DEAD
        key = "bvh:page:release_changed:" + "e" * 16
        text = ("the installed release no longer matches its manifest")
        dead = remote_writes.RemoteWriter(
            governor.db, lane="governor", policy=governor.page_policy,
            repo=REPO, gate=governor.gate(), processes=(whom,),
            owner_id="governor")
        self.addCleanup(dead.close)
        intent, how, _result = dead.begin(governor.tracker, kind="page",
                                          target=TICKET, body=text, key=key)
        self.assertEqual(how, "new", "the key was already written")
        lease = governor.leases().acquire_remote_write(
            REPO, "governor/%d/%s/holder" % (whom.pid, whom.created_at),
            (whom,), int(lease_ends_in))
        dead.claim(intent, lease)
        governor.tracker.comment(TICKET,
                                 remote_writes.body_with_key(text, key), key)
        self.assertEqual(self._state_of(key), "WRITTEN",
                         "the attempt was not left open")
        return key, lease

    def _settle_rows(self, report):
        return ((getattr(report, "dispatch", None) or {}).get("settled_writes")
                or {})

    def _state_of(self, key):
        row = self.conn.execute(
            "SELECT state FROM remote_write_intents WHERE key=?",
            (key,)).fetchone()
        return row["state"] if row is not None else None

    def test_a_live_holder_s_lease_is_named_in_the_tick(self):
        # the holder is a living process with its own creation time: a lease in
        # force is the bound, and the tick must name it (LED-4: a dead holder is
        # no bound; a live one is)
        governor = self.governor()
        live = ifc.ProcessIdentity(os.getpid(),
                                   ifc.process_creation_time(os.getpid()))
        self.assertIsNotNone(live.created_at, "the live identity has no time")
        key, lease = self._page_left_open(governor, lease_ends_in=60,
                                          who=live)
        body = self._settle_rows(self.tick(governor))
        self.assertEqual(body.get("state"), "swept", body)
        entry = (body.get("settled") or [{}])[0]
        self.assertEqual(entry.get("key"), key, body)
        self.assertEqual(entry.get("state"), "WRITTEN",
                         "the tick does not say what the row is: %s" % (body,))
        self.assertFalse(entry.get("sent"), body)
        self.assertIn("lease_held", str(entry.get("reason")),
                      "the tick does not name the lease that holds the settle: "
                      "%s" % (body,))
        self.assertEqual(self._state_of(key), "WRITTEN",
                         "the row settled while a living holder's lease stood")

    def test_a_dead_holder_s_lease_is_no_bound_and_the_tick_settles(self):
        # the twin: the holder is dead, so under LED-4 R24 the restart's one
        # look-up runs without waiting the lease out — one send, one row
        governor = self.governor()
        key, lease = self._page_left_open(governor, lease_ends_in=60)
        body = self._settle_rows(self.tick(governor))
        self.assertEqual(self._state_of(key), "CONFIRMED",
                         "a dead holder's lease held the settle: %s" % (body,))
        entry = (body.get("settled") or [{}])[0]
        self.assertEqual(entry.get("state"), "CONFIRMED", body)
        self.assertEqual(entry.get("outcome"), "LANDED", body)
        self.assertFalse(entry.get("sent"),
                         "the settle sent a second write: %s" % (body,))
        comments = [one for one in governor._raw_tracker.comments.get(TICKET, ())
                    if key in str(one.body)]
        self.assertEqual(len(comments), 1,
                         "the settle wrote a second comment: %s" % (comments,))


    def test_the_row_settles_in_one_tick_once_the_lease_has_ended(self):
        governor = self.governor()
        key, lease = self._page_left_open(governor, lease_ends_in=60)
        # the lease is taken with its own window; its end is put in the past,
        # which is exactly what the store holds sixty seconds later
        self.conn.execute("UPDATE leases SET ends_at=? WHERE id=?",
                          (clock.after(governor.now(), -1), lease.lease_id))
        self.conn.commit()
        body = self._settle_rows(self.tick(governor))
        self.assertEqual(self._state_of(key), "CONFIRMED",
                         "the row did not settle once its lease ended: %s"
                         % (body,))
        entry = (body.get("settled") or [{}])[0]
        self.assertEqual(entry.get("state"), "CONFIRMED", body)
        self.assertEqual(entry.get("outcome"), "LANDED",
                         "the settle did not name its result: %s" % (body,))
        comments = [one for one in governor._raw_tracker.comments.get(TICKET, ())
                    if key in str(one.body)]
        self.assertEqual(len(comments), 1,
                         "the settle wrote a second comment: %s" % (comments,))
        again = self._settle_rows(self.tick(governor))
        self.assertEqual(again.get("state"), "nothing_open",
                         "a settled row was looked at again: %s" % (again,))


if __name__ == "__main__":
    unittest.main()
