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
import remote_writes  # noqa: E402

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


class AskHost:
    """A code host that says the platform's answer is required (a stand-in).

    Only Bitbucket's withdrawal declares `answer_required` in the product; the
    window node needs that declaration to reach `_unanswered`, and it models the
    fact rather than the platform.
    """

    def __init__(self):
        self.inner = gov_kit.adapter_doubles.StrictCodeHost()

    def answer_required(self, intent):
        return True

    def __getattr__(self, name):
        return getattr(self.inner, name)


class KindsSettle(GovCase):
    """LED-2#5 and LED-4#7: after **each kind** of remote write, and the window
    on a kind that is not a page.

    `wiring.settle_writes` groups every open intent by the adapter its object
    stands on (`remote_writes.adapter_of`) and looks each up in that adapter,
    for every kind in `remote_writes.KIND_TABLE`; the mission's smoke reached a
    page alone. Here one intent of each of the four kinds the audit names is left
    open by a killed writer — its object on the platform, its reply never read —
    and one tick settles all four, each on its own side, with no second write.
    The settle window then holds on a `comment` the way the page's node shows it
    for a page: a living holder's lease is named, and the row settles once it
    ends.
    """

    def writer(self, governor, who=None):
        import remote_writes
        writer = remote_writes.RemoteWriter(
            governor.db, lane="governor", policy=governor.page_policy,
            repo=REPO, gate=governor.gate(), processes=(who or DEAD,),
            owner_id="governor")
        self.addCleanup(writer.close)
        return writer

    def leave_open(self, governor, writer, adapter, kind, key, target, text,
                   write, lease):
        intent, how, _result = writer.begin(adapter, kind=kind, target=target,
                                            body=text, key=key)
        self.assertEqual(how, "new", key)
        writer.claim(intent, lease)
        write(remote_writes.body_with_key(text, key), key)
        return key

    def lease(self, governor, who=None, ends_in=60):
        whom = who or DEAD
        return governor.leases().acquire_remote_write(
            REPO, "governor/%d/%s/holder" % (whom.pid, whom.created_at),
            (whom,), int(ends_in))

    def state_of(self, key):
        row = self.conn.execute("SELECT state FROM remote_write_intents WHERE "
                                "key=?", (key,)).fetchone()
        return row["state"] if row is not None else None

    def open_pr(self, host):
        """A pull request the platform holds: its branch, then the open."""
        head = gov_kit.adapter_doubles.HEAD_SHA
        host.refs["topic/settle"] = head
        return host.open_pr("topic/settle", gov_kit.adapter_doubles.BASE_REF,
                            "a change", "a body", "bvh:pr-open:settle")

    def test_every_kind_is_looked_up_and_settled_in_one_tick(self):
        governor = self.governor()
        writer = self.writer(governor)
        tracker, host = governor._raw_tracker, governor._raw_code_host
        number = self.open_pr(host)
        head = host.pr_state(number).head_sha
        lease = self.lease(governor)
        keys = {
            "comment": self.leave_open(
                governor, writer, governor.tracker, "comment",
                "bvh:comment:" + "a" * 16, TICKET, "a comment",
                lambda body, key: tracker.comment(TICKET, body, key), lease),
            "field_write": self.leave_open(
                governor, writer, governor.tracker, "field_write",
                "bvh:field:" + "b" * 16, TICKET, "an assignment",
                lambda body, key: tracker.set_field(TICKET, "assignment", body,
                                                    "0", key), lease),
            "status_write": self.leave_open(
                governor, writer, governor.tracker, "status_write",
                "bvh:transition:" + "c" * 16, TICKET, "a transition",
                lambda body, key: tracker.transition(TICKET, "VERIFY", "t-1",
                                                     key), lease),
            "approval": self.leave_open(
                governor, writer, governor.code_host, "approval",
                "bvh:approval:" + "d" * 16, str(number), "an approval",
                lambda body, key: host.approve(number, head, key), lease),
        }
        body = (self.tick(governor).dispatch or {}).get("settled_writes") or {}
        self.assertEqual(body.get("state"), "swept", body)
        entries = {one.get("key"): one for one in body.get("settled") or ()}
        for kind, key in keys.items():
            with self.subTest(kind=kind):
                self.assertIn(key, entries, (kind, body))
                self.assertEqual(entries[key].get("state"), "CONFIRMED",
                                 (kind, entries[key]))
                self.assertEqual(entries[key].get("outcome"), "LANDED",
                                 (kind, entries[key]))
                self.assertFalse(entries[key].get("sent"),
                                 (kind, "the settle wrote again"))
                self.assertEqual(self.state_of(key), "CONFIRMED", kind)
        # one comment, one field value, one transition: nothing was sent twice
        self.assertEqual(len([one for one in tracker.comments.get(TICKET, ())
                              if keys["comment"] in str(one.body)]), 1)
        again = (self.tick(governor).dispatch or {}).get("settled_writes") or {}
        self.assertEqual(again.get("state"), "nothing_open", again)

    def test_the_age_window_is_reached_without_a_competing_lease(self):
        """LED-4#7, rebuilt: `_unanswered`'s **age** rule (`remote_writes.py:1158`).

        The write returned and its answer was never read, and no lease is claimed
        (`body_ref` empty), so the row is doubt because of the clock alone: while
        the answer is younger than `SETTLE_SECONDS` the settle will not call it
        absent. `answer_required` is the host's own declaration (Bitbucket's
        withdrawal); this stand-in declares it for the kind under test.
        """
        governor = self.governor()
        host = AskHost()
        gated = governor.gate().gated_code_host(host)
        writer = self.writer(governor)
        key = "bvh:pr-open:" + "f" * 16
        intent, how, _result = writer.begin(gated, kind="pr_open", target="1",
                                            body="a change", key=key)
        self.assertEqual(how, "new")
        writer._returned(intent)              # the call returned, unread
        row = self.conn.execute("SELECT body_ref, state FROM "
                                "remote_write_intents WHERE key=?",
                                (key,)).fetchone()
        self.assertIsNone(row["body_ref"], "a lease was claimed")
        outcomes = writer.reconcile(gated, keys=[key])
        self.assertEqual(len(outcomes), 1, outcomes)
        out = outcomes[0]
        self.assertFalse(out.sent, out.why)
        self.assertIn("under", out.why, out.why)
        self.assertEqual(
            self.conn.execute("SELECT state FROM remote_write_intents WHERE "
                              "key=?", (key,)).fetchone()["state"],
            "OUTCOME_UNKNOWN", out.why)


if __name__ == "__main__":
    unittest.main()
