#!/usr/bin/env python3
"""test_anchor_round3 — blocker R2: the anchor stops for good after ordinary events.

Each case is one line of the round-3 review (`C:\\Dev\\scratch\\bvharness\\review\\pr153r2-tmp\\h1.log`
reproduces them on `d243e41`):

  * a kill between the posted row and the comment, and an outage that wrote
    nothing, are settled by lookup at the next tick and posted again — never a
    withholding that lasts;
  * a restored history is withheld, and only an explicit recorded act (who, the
    reason, both heads) lets the post proceed — and only while both heads still
    match it;
  * a foreign comment is reported once, does not stop the post, and never makes
    an event id repeat;
  * a new or emptied store reads the tracker before it says "empty";
  * the newest comment is chosen by its time and id, not by list order.

Run: python -m unittest discover -s core/tests -v
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import anchor  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402

NOW = "2026-12-21T00:00:00"
LATER = "2026-12-21T12:00:00"
ISSUE = "ISSUE-1"
OWN = "governor-bot"
OTHER = "some-agent"


class FakeTracker:
    def __init__(self):
        self.comments = []
        self.writes = 0
        self.down = False
        self.lose_reply = False
        self.reverse = False
        self._clock = 0

    def comment(self, key, body, intent_key):
        if self.down:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN,
                                       "down; nothing was written")
        self.add(body, intent_key)
        if self.lose_reply:
            self.lose_reply = False
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the reply was lost after the write")
        return ifc.Delivery("written", remote_id=self.comments[-1].comment_id,
                            key=intent_key)

    def add(self, body, key, author=OWN):
        self._clock += 1
        self.comments.append(ifc.Comment(
            "c%d" % (len(self.comments) + 1), author,
            "2026-12-21T00:%02d:00" % self._clock, body, key))
        self.writes += 1
        return self.comments[-1]

    def read_comments(self, key):
        return list(reversed(self.comments)) if self.reverse else list(self.comments)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-anchor3-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def store(self, name="control.db"):
        made = ledger.Ledger.create(self.tmp / "state" / name, at=NOW)
        self.addCleanup(made.close)
        return made

    def history(self, store, count=3, payload=None):
        conn = store.connection()
        for number in range(1, count + 1):
            store.append(conn, ifc.Event(
                event_id="EV-%d" % number, kind="note", entity_type="ticket",
                entity_id="PROJ-1", at=NOW, payload=payload or {}), number - 1)
        return store.chain_head(conn)

    def post(self, store, tracker, at=NOW, author=OWN):
        return anchor.post(store, tracker, ISSUE, at=at, author=author)

    def patch(self, store, anchor_record):
        """Put one confirmed anchor row into a store, as a restore carries it."""
        store.connection().execute(
            "INSERT INTO anchors(id, at, events_seq, chain_head, posted_readback, "
            "poster, confirmed_at, state) VALUES(?, ?, ?, ?, ?, 'governor', ?, "
            "'confirmed')", (anchor_record.anchor_id, NOW, anchor_record.seq,
                             anchor_record.head, anchor_record.posted_readback,
                             NOW))

    def restored_pair(self):
        """A tracker one anchor ahead of the store the backup was restored from."""
        live = self.store("live.db")
        self.history(live)
        tracker = FakeTracker()
        first = self.post(live, tracker)
        self.assertEqual(first.state, "confirmed")
        live.append(live.connection(), ifc.Event(
            event_id="EV-4", kind="note", entity_type="ticket",
            entity_id="PROJ-1", at=NOW), 3)
        second = self.post(live, tracker, at=LATER)
        self.assertEqual(second.state, "confirmed")
        restored = self.store("restored.db")
        self.history(restored)
        self.patch(restored, first)
        return restored, tracker


class Kill(Base):
    """A kill between the row and the comment is settled at the next tick."""

    def test_a_kill_between_the_row_and_the_comment_is_posted_again(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        original = tracker.comment

        def dying(key, body, intent_key):
            raise SystemExit(9)          # the process dies inside the call

        tracker.comment = dying
        with self.assertRaises(SystemExit):
            self.post(store, tracker, at=LATER)
        self.assertEqual(tracker.writes, 1, "the tracker wrote nothing")
        tracker.comment = original
        recovered = self.post(store, tracker, at=LATER)
        self.assertEqual(recovered.state, "confirmed",
                         f"the anchor stopped after a kill: {recovered}")
        self.assertEqual(tracker.writes, 2, "the head was never posted")

    def test_an_outage_that_wrote_nothing_is_posted_again(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        tracker.down = True
        first = self.post(store, tracker)
        self.assertEqual(first.state, "failed")
        tracker.down = False
        second = self.post(store, tracker, at=LATER)
        self.assertEqual(second.state, "confirmed", second)
        self.assertEqual(tracker.writes, 1)

    def test_a_read_that_fails_at_the_start_refuses_and_writes_nothing(self):
        store = self.store()
        self.history(store)

        class Blind(FakeTracker):
            def read_comments(self, key):
                raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                           ifc.ADAPTER_UNKNOWN, "blind")

        blind = Blind()
        with self.assertRaises(ifc.InterfaceRefused):
            self.post(store, blind)
        self.assertEqual(store.connection().execute(
            "SELECT COUNT(*) FROM anchors").fetchone()[0], 0)
        self.assertEqual(self.post(store, FakeTracker(), at=LATER).state,
                         "confirmed")

    def test_a_refusal_with_the_tracker_unreadable_stays_unknown(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        tracker.down = True

        class BlindOnSettle(FakeTracker):
            """The start-of-call read works; the read after the refusal fails."""

            calls = 0

            def read_comments(self, key):
                self.calls += 1
                if self.down and self.calls % 2 == 0:
                    raise ifc.InterfaceRefused("TrackerAdapter",
                                               "read_comments",
                                               ifc.ADAPTER_UNKNOWN, "blind")
                return FakeTracker.read_comments(self, key)

        blind = BlindOnSettle()
        first = self.post(store, blind)
        self.assertEqual(first.state, "confirmed")
        blind.down = True          # the comment call fails and the settle read too
        unknown = self.post(store, blind, at=LATER)
        self.assertEqual(unknown.state, "posted", unknown)
        blind.down = False
        settled = self.post(store, blind, at=LATER)
        self.assertEqual(settled.state, "confirmed", settled)


class Restored(Base):
    """A restored history is withheld until an explicit act accepts it."""

    def restored(self):
        store = self.store("live.db")
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        # the store is restored from a backup taken before the second anchor
        older = self.store("restored.db")
        self.history(older)
        older.connection().execute(
            "INSERT INTO anchors(id, at, events_seq, chain_head, posted_readback, "
            "poster, confirmed_at, state) SELECT id, at, events_seq, chain_head, "
            "posted_readback, poster, confirmed_at, state FROM anchors") if False \
            else None
        return older, tracker

    def test_a_restored_history_is_withheld_until_an_act_accepts_it(self):
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld", withheld)
        self.assertIn("restored", withheld.detail.lower())
        self.assertEqual(withheld.tracker_seq, 5)
        self.assertEqual(withheld.local_seq, 3)
        # the explicit act, with who and why
        anchor.accept_restored(restored, withheld, "the-owner",
                               "the restore is the history we keep")
        accepted = self.post(restored, tracker, at=LATER)
        self.assertEqual(accepted.state, "confirmed", accepted)
        self.assertEqual(tracker.writes, 3)

    def test_the_acceptance_stops_matching_when_the_tracker_moves(self):
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        anchor.accept_restored(restored, withheld, "the-owner", "keep it")
        self.assertEqual(self.post(restored, tracker, at=LATER).state,
                         "confirmed")
        # another process posts an anchor: the accepted heads are no longer the
        # tracker's newest, so the acceptance does not cover it
        tracker.add(anchor.body_for("anchor-9-9", 9, "b" * 64),
                    "bvh:anchor-9-9", author=OWN)
        again = self.post(restored, tracker, at=LATER)
        self.assertEqual(again.state, "withheld",
                         "the acceptance outlived the tracker's head")
        self.assertIn("restored", again.detail.lower())

    def test_an_acceptance_needs_who_and_why(self):
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        for actor, reason in (("", "why"), ("someone", ""), (" ", " ")):
            with self.subTest(actor=actor, reason=reason):
                with self.assertRaises(ifc.InterfaceRefused):
                    anchor.accept_restored(restored, withheld, actor, reason)


class Foreign(Base):
    def test_a_foreign_comment_is_reported_once_and_does_not_stop_the_post(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        tracker.add(anchor.body_for("anchor-99-9", 99, "a" * 64),
                    "bvh:anchor-99-9", author=OTHER)
        for tick in range(3):
            result = self.post(store, tracker, at=LATER)
            self.assertEqual(result.state, "confirmed",
                             f"tick {tick} stopped on a foreign comment: {result}")
        pages = store.connection().execute(
            "SELECT entity_id, payload FROM events WHERE kind='page'").fetchall()
        foreign = [row for row in pages if OTHER in row[1]]
        self.assertEqual(len(foreign), 1,
                         f"the foreign comment was reported {len(foreign)} times")
        ids = [row[0] for row in store.connection().execute(
            "SELECT id FROM events").fetchall()]
        self.assertEqual(len(ids), len(set(ids)), "an event id repeated")

    def test_the_newest_comment_is_chosen_by_time_and_id(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        self.assertEqual(self.post(store, tracker, at=LATER).state, "confirmed")
        tracker.reverse = True
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "confirmed",
                         f"list order decided the newest comment: {result}")


class Empty(Base):
    def test_a_new_store_reads_the_tracker_before_it_says_empty(self):
        live = self.store("live.db")
        self.history(live)
        tracker = FakeTracker()
        self.assertEqual(self.post(live, tracker).state, "confirmed")
        fresh = self.store("fresh.db")
        result = self.post(fresh, tracker)
        self.assertEqual(result.state, "withheld")
        self.assertIn("tracker", result.detail.lower())

    def test_an_empty_store_with_an_empty_tracker_is_empty(self):
        store = self.store()
        result = self.post(store, FakeTracker())
        self.assertEqual(result.state, "empty")

    def test_an_emptied_log_under_anchor_rows_is_withheld(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        conn = store.connection()
        for name in ("events_no_delete", "events_guard_del"):
            conn.execute("DROP TRIGGER " + name)
        conn.execute("DELETE FROM events")
        self.assertEqual(self.post(store, tracker, at=LATER).state, "withheld")
