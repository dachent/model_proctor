#!/usr/bin/env python3
"""test_anchor — P02 acceptance item `led-1-anchor-prefix-rewrite-caught`.

LED-1 R22: the anchor is the part of the chain that lives outside this machine,
so before each post the governor reads **every** anchor comment of the
configured own account back from the tracker, recomputes the local chain once,
and requires each comment to agree with it at the sequence number the comment
states. A comment that does not, a comment no local row records, a confirmed row
whose stored head is not the chain's, and a confirmed row whose comment is gone
are each a deviation: the post is withheld and pages, and only a recorded act
(`accept_restored`, who and why) sets exactly those deviations aside.

Each class below holds one of those rules, plus the round-2/round-3 cases the
lanes before this one were sent back for: a rewritten prefix (the acceptance
item), a missing or dropped local row, a foreign comment, an outage, a kill, a
restored history, an emptied log, and the two ticks at once.

Run: python -m unittest discover -s core/tests -v
"""
import dataclasses
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import anchor  # noqa: E402
import backup  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger  # noqa: E402

NOW = "2026-12-21T00:00:00"
LATER = "2026-12-21T12:00:00"
ISSUE = "ISSUE-1"
OWN = "governor-bot"
OTHER = "some-agent"


class FakeTracker:
    """A recorded tracker: comments by key, and every failure the cases need."""

    def __init__(self):
        self.comments = []
        self.writes = 0
        self.down = False
        self.lose_reply = False
        self.reverse = False
        self.mode = None
        self.pending = None
        self.author = OWN
        self._clock = 0

    def comment(self, key, body, intent_key):
        mode, self.mode = self.mode, None
        if mode == "down" or self.down:
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN,
                                       "down; nothing was written")
        self._clock += 1
        comment = ifc.Comment("c%d" % (len(self.comments) + 1), self.author,
                              "2026-12-21T00:%02d:00" % self._clock, body,
                              intent_key)
        if mode == "late":
            self.pending = comment
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN, "timeout")
        self.comments.append(comment)
        self.writes += 1
        if mode == "kill":
            raise KeyboardInterrupt
        if mode == "lose" or self.lose_reply:
            self.lose_reply = False
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the reply was lost after the write")
        return ifc.Delivery("written", remote_id=comment.comment_id, key=intent_key)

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
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-anchor-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def store(self, name="control.db"):
        path = self.tmp / "state" / name
        made = ledger.Ledger.create(path, at=NOW)
        self.addCleanup(made.close)
        made.p = path
        return made

    def history(self, store, rewritten=False, count=3, payload=None):
        conn = store.connection()
        for number in range(1, count + 1):
            body = dict(payload or {})
            if rewritten and number == 2:
                body = {"rewritten": True}
            store.append(conn, ifc.Event(
                event_id="EV-%d" % number, kind="state", entity_type="ticket",
                entity_id="PROJ-1", at=NOW, payload=body), number - 1)
        return store.chain_head(conn)

    def add(self, store, count=1):
        conn = store.connection()
        self._n = getattr(self, "_n", 0)
        for _ in range(count):
            self._n += 1
            revision = store.current_revision(conn, "note", "N-%d" % self._n)
            store.append(conn, ifc.Event(
                event_id="NOTE-%d" % self._n, kind="note", entity_type="note",
                entity_id="N-%d" % self._n, at=NOW), revision)

    def post(self, store, tracker, at=NOW, author=OWN):
        return anchor.post(store, tracker, ISSUE, at=at, author=author)

    def pages(self, store):
        return store.connection().execute(
            "SELECT COUNT(*) FROM events WHERE kind='page'").fetchone()[0]

    def patch(self, store, record, state="confirmed"):
        """Put one anchor row into a store, as a restore carries it."""
        store.connection().execute(
            "INSERT INTO anchors(id, at, events_seq, chain_head, posted_readback, "
            "poster, confirmed_at, state) VALUES(?, ?, ?, ?, ?, 'governor', ?, "
            "?)", (record.anchor_id, NOW, record.seq, record.head,
                   record.posted_readback, NOW, state))

    def restored_pair(self):
        """A tracker one anchor ahead of the store the backup was restored from."""
        live = self.store("live.db")
        self.history(live)
        tracker = FakeTracker()
        first = self.post(live, tracker)
        self.assertEqual(first.state, "confirmed")
        self.add(live)
        second = self.post(live, tracker, at=LATER)
        self.assertEqual(second.state, "confirmed")
        restored = self.store("restored.db")
        self.history(restored)
        self.patch(restored, first)
        return restored, tracker


class Rewrite(Base):
    """The acceptance item: a rewritten prefix is caught by the tracker."""

    def carry_anchor(self, target, anchor_id, source_head, source_seq, readback,
                     state="confirmed"):
        """Copy the anchor row forward: what a rewrite does to stay consistent.

        It keeps the row's id, so the tracker's comment for it is still found;
        only the head it names is the doctored one.
        """
        target.connection().execute(
            "INSERT INTO anchors(id, at, events_seq, chain_head, posted_readback, "
            "poster, confirmed_at, state, note) VALUES(?, ?, ?, ?, ?, 'governor', "
            "?, ?, 'carried by the rewrite')",
            (anchor_id, NOW, source_seq, source_head, readback, NOW, state))

    def test_a_rewritten_prefix_withholds_the_post(self):
        original = self.store("original.db")
        seq, head = self.history(original)
        tracker = FakeTracker()
        first = anchor.post(original, tracker, ISSUE, at=NOW, author=OWN)
        self.assertEqual(first.state, "confirmed")
        self.assertEqual((first.seq, first.head), (seq, head))
        self.assertEqual(len(tracker.comments), 1)

        # the doctored copy: one event rewritten, every later hash recomputed by
        # this store's own appends, and the anchor row carried forward with the
        # doctored head so the store agrees with itself
        doctored = self.store("doctored.db")
        doctored_seq, doctored_head = self.history(doctored, rewritten=True)
        self.assertEqual(doctored_seq, seq)
        self.assertNotEqual(doctored_head, head)
        self.carry_anchor(doctored, first.anchor_id, doctored_head, doctored_seq,
                          first.posted_readback)
        self.assertTrue(doctored.verify_chain(doctored.connection()),
                        "the doctored chain must be internally consistent, or "
                        "the case would only prove the chain check")

        withheld = anchor.post(doctored, tracker, ISSUE, at=LATER, author=OWN)
        self.assertEqual(withheld.state, "withheld")
        self.assertIn("head", withheld.detail.lower())
        self.assertEqual(len(tracker.comments), 1,
                         "an anchor was posted over a rewritten prefix")
        rows = doctored.connection().execute(
            "SELECT state, note FROM anchors WHERE state='withheld'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("head", rows[0][1].lower())
        self.assertIn(head, rows[0][1], "the note names both heads it compared")
        pages = doctored.connection().execute(
            "SELECT COUNT(*) FROM events WHERE kind='page'").fetchone()[0]
        self.assertEqual(pages, 1, "a withheld post pages")
        # the original store still recomputes to the head the tracker holds
        self.assertEqual(original.recompute_chain(original.connection(), seq),
                         head)

    def test_an_intact_chain_posts_and_confirms(self):
        """The clean twin: the same history, nothing rewritten, a second post."""
        original = self.store("original.db")
        self.history(original)
        tracker = FakeTracker()
        first = anchor.post(original, tracker, ISSUE, at=NOW, author=OWN)
        second = anchor.post(original, tracker, ISSUE, at=LATER, author=OWN)
        self.assertEqual((first.state, second.state), ("confirmed", "confirmed"))
        self.assertEqual(len(tracker.comments), 2)
        self.assertEqual(second.posted_readback, tracker.comments[-1].comment_id)
        row = original.connection().execute(
            "SELECT events_seq, state, posted_readback FROM anchors WHERE id=?",
            (second.anchor_id,)).fetchone()
        self.assertEqual(tuple(row), (second.seq, "confirmed",
                                      second.posted_readback))
        self.assertEqual(second.seq, 4,
                         "the first post's own event is the second head")


class LostReply(Base):
    def test_a_lost_reply_is_confirmed_by_key_and_not_posted_twice(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        tracker.lose_reply = True
        posted = anchor.post(store, tracker, ISSUE, at=NOW, author=OWN)
        self.assertEqual(posted.state, "confirmed",
                         "a reply lost after the write is settled by its key")
        self.assertEqual(len(tracker.comments), 1,
                         "the write landed even though the reply was lost")
        again = anchor.post(store, tracker, ISSUE, at=LATER, author=OWN)
        self.assertEqual(again.state, "confirmed")
        self.assertNotEqual(again.anchor_id, posted.anchor_id,
                            "the second tick posts the next head, not the same "
                            "anchor again")
        self.assertEqual(len(tracker.comments), 2)


class Head(Base):
    def test_an_empty_chain_posts_nothing(self):
        store = self.store()
        tracker = FakeTracker()
        result = anchor.post(store, tracker, ISSUE, at=NOW, author=OWN)
        self.assertEqual(result.state, "empty")
        self.assertEqual(tracker.writes, 0)
        self.assertEqual(store.connection().execute(
            "SELECT COUNT(*) FROM anchors").fetchone()[0], 0)

    def test_the_body_carries_the_seq_and_the_head(self):
        store = self.store()
        seq, head = self.history(store)
        tracker = FakeTracker()
        anchor.post(store, tracker, ISSUE, at=NOW, author=OWN)
        body = tracker.comments[0].body
        self.assertIn("seq %d" % seq, body)
        self.assertIn(head, body)
        self.assertEqual(tracker.comments[0].key,
                         "bvh:" + body.splitlines()[0].split()[1])


class TrackerTruth(Base):
    """B1: the tracker is the truth; a missing or older local row withholds."""

    def test_a_store_with_no_local_anchor_row_withholds(self):
        original = self.store("original.db")
        self.history(original)
        tracker = FakeTracker()
        first = self.post(original, tracker)
        self.assertEqual(first.state, "confirmed")
        # the same log in a store whose anchors table was emptied
        bare = self.store("bare.db")
        seq, head = self.history(bare)
        self.assertEqual(head, first.head)
        withheld = self.post(bare, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld")
        self.assertEqual(tracker.writes, 1,
                         "an anchor was posted for a log the store cannot vouch for")
        self.assertEqual(self.pages(bare), 1, "a withheld post pages")

    def test_a_dropped_newest_row_is_withheld(self):
        original = self.store("original.db")
        self.history(original)
        tracker = FakeTracker()
        first = self.post(original, tracker)
        # the store keeps an older anchor than the tracker does
        older = self.store("older.db")
        self.history(older)
        older.connection().execute(
            "INSERT INTO anchors(id, at, events_seq, chain_head, posted_readback, "
            "poster, confirmed_at, state) VALUES('anchor-0', ?, 1, ?, 'c0', "
            "'governor', ?, 'confirmed')", (NOW, "f" * 64, NOW))
        withheld = self.post(older, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld")
        self.assertIn("tracker", withheld.detail.lower())
        self.assertEqual(self.pages(older), 1)

    def test_a_foreign_comment_with_our_key_is_reported_not_trusted(self):
        original = self.store("original.db")
        self.history(original)
        tracker = FakeTracker()
        first = self.post(original, tracker)
        # the tracker now holds a comment with our key by another account
        tracker.add(anchor.body_for("forged", 3, "a" * 64),
                    "bvh:" + first.anchor_id, author=OTHER)
        doctored = self.store("doctored.db")
        self.history(doctored, rewritten=True)
        seq, head = doctored.chain_head(doctored.connection())
        doctored.connection().execute(
            "INSERT INTO anchors(id, at, events_seq, chain_head, posted_readback, "
            "poster, confirmed_at, state) VALUES(?, ?, ?, ?, 'c1', 'governor', ?, "
            "'confirmed')", (first.anchor_id, NOW, seq, head, NOW))
        withheld = self.post(doctored, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld")
        self.assertEqual(tracker.writes, 2, "no new anchor was posted")
        pages = doctored.connection().execute(
            "SELECT payload FROM events WHERE kind='page'").fetchall()
        self.assertTrue(any(OTHER in row[0] for row in pages),
                        f"the foreign comment was not reported by author: {pages}")


class Doctored(Base):
    def test_a_non_rechained_change_is_withheld_and_paged(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        conn = store.connection()
        conn.execute("DROP TRIGGER events_no_update")
        conn.execute("DROP TRIGGER events_guard_upd")
        conn.execute("UPDATE events SET payload='{\"x\":1}' WHERE id='EV-2'")
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "withheld",
                         "a store that does not recompute was posted over")
        self.assertEqual(self.pages(store), 1)
        self.assertEqual(tracker.writes, 1)

    def test_an_emptied_log_with_anchor_rows_is_withheld(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        conn = store.connection()
        for name in ("events_no_delete", "events_guard_del"):
            conn.execute("DROP TRIGGER " + name)
        conn.execute("DELETE FROM events")
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "withheld")
        self.assertEqual(self.pages(store), 1)

    def test_a_rechained_history_with_the_row_kept_is_withheld(self):
        """The led-1 mutant, exactly: only the row's head is still the old one.

        The log is rewritten and every later hash recomputed — twice — so the
        store is internally consistent, and the anchor row keeps the head the
        tracker holds. The row therefore agrees with the tracker and the comments
        agree with the row; only the **recomputed** head disagrees, and that is
        what must withhold the post.
        """
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        first = self.post(store, tracker)
        self.assertEqual(first.state, "confirmed")
        conn = store.connection()
        for name in ("events_no_update", "events_guard_upd"):
            conn.execute("DROP TRIGGER " + name)
        conn.execute("UPDATE events SET actor='evil' WHERE seq=2")
        previous = None
        for row in conn.execute("SELECT * FROM events ORDER BY seq").fetchall():
            values = {name: row[name] for name in ledger.INSERT_COLUMNS}
            link = row["prev_hash"] if previous is None else previous
            head = ledger.chain_hash(link, values)
            conn.execute("UPDATE events SET prev_hash=?, chain_hash=? WHERE seq=?",
                         (link, head, row["seq"]))
            previous = head
        self.assertTrue(store.verify_chain(conn))
        row = conn.execute("SELECT events_seq, chain_head FROM anchors "
                           "WHERE id=?", (first.anchor_id,)).fetchone()
        self.assertEqual((row[0], row[1]), (first.seq, first.head),
                         "the row keeps the tracker's head; only history moved")
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "withheld", result)
        self.assertEqual(tracker.writes, 1)
        self.assertEqual(self.pages(store), 1)


class Outage(Base):
    def test_an_outage_that_wrote_nothing_does_not_block_later_posts(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        tracker.down = True
        down = self.post(store, tracker)
        self.assertNotIn(down.state, ("confirmed",),
                         "a down tracker confirmed an anchor")
        tracker.down = False
        recovered = self.post(store, tracker, at=LATER)
        self.assertEqual(recovered.state, "confirmed",
                         f"the outage left a row that blocks posts: {recovered}")
        self.assertEqual(tracker.writes, 1)

    def test_a_read_that_fails_leaves_the_post_unknown_not_settled(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")

        class Blind(FakeTracker):
            def read_comments(self, key):
                raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                           ifc.ADAPTER_UNKNOWN, "blind")

        blind = Blind()
        blind.comments = tracker.comments
        with self.assertRaises(ifc.InterfaceRefused):
            self.post(store, blind, at=LATER)
        self.assertEqual(tracker.writes, 1)


class Transaction(Base):
    def test_the_post_refuses_inside_a_callers_transaction(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        conn = store.connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(ifc.InterfaceRefused):
                self.post(store, tracker)
        finally:
            conn.execute("ROLLBACK")
        self.assertEqual(tracker.writes, 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM anchors"
                                      ).fetchone()[0], 0)
        # and it works once the transaction is over
        self.assertEqual(self.post(store, tracker).state, "confirmed")


class Body(Base):
    def test_a_body_with_two_heads_is_refused(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        first = self.post(store, tracker)
        body = tracker.comments[0].body
        head = first.head
        tracker.comments[0] = ifc.Comment(
            "c1", OWN, NOW, "head %s\nseq 3\nhead %s\nbvh:%s"
            % (head, "e" * 64, first.anchor_id), "bvh:" + first.anchor_id)
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "withheld")
        self.assertEqual(tracker.writes, 1)

    def test_a_comment_with_our_key_that_is_not_our_body_withholds(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        tracker.add("some other text entirely", "bvh:anchor-99-9")
        written = tracker.writes
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "withheld", result)
        self.assertIn("four lines", result.detail)
        self.assertEqual(tracker.writes, written, "an anchor was posted anyway")

    def test_the_configured_account_is_required(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            anchor.post(store, tracker, ISSUE, at=NOW, author=None)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertEqual(tracker.writes, 0)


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

    def test_an_edited_comment_withholds_again_after_the_act(self):
        """The act sets aside the deviations *seen now*, not the history."""
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        anchor.accept_restored(restored, withheld, "the-owner", "keep it")
        self.assertEqual(self.post(restored, tracker, at=LATER).state,
                         "confirmed")
        # the comment that was set aside is edited: same id, another head
        target = [item for item in withheld.deviations
                  if item[0] == "mismatch"][0][1]
        for index, comment in enumerate(tracker.comments):
            parsed = anchor.parse_body(comment.body)
            if parsed is not None and parsed[0] == target:
                tracker.comments[index] = dataclasses.replace(
                    comment, body=anchor.body_for(parsed[0], parsed[1],
                                                  "c" * 64))
        again = self.post(restored, tracker, at=LATER)
        self.assertEqual(again.state, "withheld", again)
        self.assertIn("another head", again.detail or "another head")

    def test_the_acceptance_comment_names_who_why_and_the_heads(self):
        """S1: the next comment on the tracker carries the act, not a code."""
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        anchor.accept_restored(restored, withheld, "the-owner",
                               "the restore is the history we keep")
        accepted = self.post(restored, tracker, at=LATER)
        self.assertEqual(accepted.state, "confirmed")
        body = tracker.comments[-1].body
        self.assertIn("acceptance the-owner: the restore is the history we keep",
                      body)
        self.assertIn("%d set aside" % len(withheld.deviations), body)
        self.assertIn("old ", body)
        self.assertIn("new ", body)
        # and the body still parses, so the next tick reads it back as ours
        self.assertIsNotNone(anchor.parse_body(body))

    def test_a_confirmed_row_whose_comment_is_gone_withholds(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        tracker.comments.pop()
        self.add(store)
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "withheld", result)
        self.assertIn("no such comment", result.detail)

    def test_a_broken_log_cannot_be_accepted(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        conn = store.connection()
        for name in ("events_no_update", "events_guard_upd"):
            conn.execute("DROP TRIGGER " + name)
        conn.execute("UPDATE events SET payload='{\"x\":1}' WHERE id='EV-2'")
        withheld = self.post(store, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld")
        self.assertEqual(withheld.deviations, (("broken_chain", "", 0, ""),))
        with self.assertRaises(ifc.InterfaceRefused):
            anchor.accept_restored(store, withheld, "the-owner", "please")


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


class LocalHead(Base):
    def test_the_local_head_that_disagrees_with_the_tracker_is_withheld(self):
        """The row names one head, the chain another: withheld, not confirmed."""
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        first = self.post(store, tracker)
        self.assertEqual(first.state, "confirmed")
        conn = store.connection()
        try:
            conn.execute("DROP TRIGGER anchors_guard_upd")
        except sqlite3.OperationalError:
            pass
        conn.execute("UPDATE anchors SET chain_head=? WHERE id=?",
                     ("f" * 64, first.anchor_id))
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "withheld")
        self.assertIn("names head", result.detail)


class Late(Base):
    def test_a_late_comment_that_agrees_with_the_chain_is_no_deviation(self):
        """Rule 5: no newest comment, so a late one is harmless."""
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        self.add(store)
        tracker.mode = "late"
        failed = self.post(store, tracker, at=LATER)
        self.assertEqual(failed.state, "failed")
        self.assertEqual(self.post(store, tracker, at=LATER).state, "confirmed")
        # the comment of the timed-out attempt lands afterwards, at the head it
        # stated, and every tick still agrees with the chain
        tracker.comments.append(tracker.pending)
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "confirmed", result)

    def test_a_late_comment_with_another_head_withholds(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        self.add(store)
        tracker.mode = "late"
        self.assertEqual(self.post(store, tracker, at=LATER).state, "failed")
        self.assertEqual(self.post(store, tracker, at=LATER).state, "confirmed")
        parsed = anchor.parse_body(tracker.pending.body)
        pending = dataclasses.replace(
            tracker.pending,
            body=anchor.body_for(parsed[0], parsed[1], "d" * 64))
        tracker.comments.append(pending)
        result = self.post(store, tracker, at=LATER)
        self.assertEqual(result.state, "withheld", result)


class Ids(Base):
    def test_an_anchor_id_is_never_reused_across_a_restore(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        first = self.post(store, tracker)
        backup_path = self.tmp / "b.db"
        backup.take(store, backup_path, at=NOW)
        seen = {first.anchor_id}
        for _ in range(3):
            self.add(store)
            posted = self.post(store, tracker, at=LATER)
            self.assertEqual(posted.state, "confirmed", posted)
            seen.add(posted.anchor_id)
        store.close()
        backup.restore(backup_path, store.p, at=NOW, replace=True)
        store = ledger.Ledger.open(store.p)
        self.addCleanup(store.close)
        self.add(store)
        withheld = self.post(store, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld", withheld)
        anchor.accept_restored(store, withheld, "the-owner", "keep it")
        after = self.post(store, tracker, at=LATER)
        self.assertEqual(after.state, "confirmed", after)
        self.assertNotIn(after.anchor_id, seen,
                         "an anchor id came back after a restore")
        ids = [row[0] for row in store.connection().execute(
            "SELECT id FROM anchors").fetchall()]
        self.assertEqual(len(ids), len(set(ids)))


class Confirm(Base):
    """A false "confirmed" is the worst fault of this module (rule 8)."""

    def test_a_comment_with_our_id_and_another_head_is_not_confirmed(self):
        store = self.store()
        self.history(store)

        class Forging(FakeTracker):
            def comment(self, key, body, intent_key):
                anchor_id = body.splitlines()[0].split()[1]
                self.comments.append(ifc.Comment(
                    "c-forged", OWN, NOW,
                    anchor.body_for(anchor_id, 3, "e" * 64), intent_key))
                raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                           ifc.ADAPTER_UNKNOWN, "timeout")

        result = self.post(store, Forging())
        self.assertEqual(result.state, "withheld", result)
        self.assertIn("another head", result.detail)
        row = store.connection().execute(
            "SELECT state FROM anchors WHERE id=?", (result.anchor_id,)).fetchone()
        self.assertEqual(row[0], "withheld", "a mismatched comment confirmed the row")

    def test_a_comment_read_back_with_another_head_is_not_confirmed(self):
        store = self.store()
        self.history(store)

        class Doctoring(FakeTracker):
            def comment(self, key, body, intent_key):
                anchor_id = body.splitlines()[0].split()[1]
                self._clock += 1
                self.comments.append(ifc.Comment(
                    "c1", OWN, NOW,
                    anchor.body_for(anchor_id, 3, "e" * 64), intent_key))
                self.writes += 1
                return ifc.Delivery("written", remote_id="c1", key=intent_key)

        result = self.post(store, Doctoring())
        self.assertEqual(result.state, "withheld", result)
        self.assertEqual(self.pages(store), 1)

    def test_a_write_that_is_not_readable_is_posted_not_confirmed(self):
        store = self.store()
        self.history(store)

        class Blind(FakeTracker):
            def comment(self, key, body, intent_key):
                self.writes += 1
                return ifc.Delivery("written", remote_id="c-lost", key=intent_key)

        result = self.post(store, Blind())
        self.assertEqual(result.state, "posted", result)
        row = store.connection().execute(
            "SELECT state FROM anchors WHERE id=?", (result.anchor_id,)).fetchone()
        self.assertEqual(row[0], "posted")
        # ... and the next tick settles it as not posted and posts again
        tracker = FakeTracker()
        again = self.post(store, tracker, at=LATER)
        self.assertEqual(again.state, "confirmed", again)
        self.assertEqual(tracker.writes, 1)


WORKER = r'''
import json
import sys
import time

sys.path.insert(0, sys.argv[1])
import anchor
import interfaces as ifc
import ledger

db, tracker_path, before, after = (sys.argv[2], sys.argv[3],
                                   float(sys.argv[4]), float(sys.argv[5]))


class Tracker:
    def comment(self, key, body, intent_key):
        time.sleep(before)
        cid = "c%020d" % time.time_ns()
        with open(tracker_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps([cid, "governor-bot", "2026-12-21T00:00:00",
                                     body, intent_key]) + "\n")
        time.sleep(after)
        return ifc.Delivery("written", remote_id=cid, key=intent_key)

    def read_comments(self, key):
        try:
            text = open(tracker_path, encoding="utf-8").read()
        except OSError:
            return []
        return [ifc.Comment(*json.loads(line)) for line in text.splitlines()]


store = ledger.Ledger.open(db)
try:
    result = anchor.post(store, Tracker(), "ISSUE-1",
                         at="2026-12-21T00:00:00", author="governor-bot")
    print(json.dumps({"state": result.state}))
except ifc.InterfaceRefused as exc:
    print(json.dumps({"refused": exc.code}))
finally:
    store.close()
'''


class Concurrency(Base):
    def test_two_ticks_at_once_one_posts_and_one_refuses_lock_held(self):
        """Rule 9: the tick is one BEGIN IMMEDIATE, and it does not queue."""
        store = self.store()
        self.history(store)
        worker = self.tmp / "tick.py"
        worker.write_text(WORKER, encoding="utf-8")
        tracker = self.tmp / "tracker.jsonl"
        slow = subprocess.Popen(
            [sys.executable, str(worker), str(ROOT / "core"), str(store.p),
             str(tracker), "2.0", "0.0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.6)
        fast = subprocess.Popen(
            [sys.executable, str(worker), str(ROOT / "core"), str(store.p),
             str(tracker), "0.0", "0.0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out_slow, err_slow = slow.communicate(timeout=120)
        out_fast, err_fast = fast.communicate(timeout=120)
        self.assertEqual(slow.returncode, 0, err_slow)
        self.assertEqual(fast.returncode, 0, err_fast)
        results = [json.loads(out_slow.strip().splitlines()[-1]),
                   json.loads(out_fast.strip().splitlines()[-1])]
        states = sorted(result.get("state") or result.get("refused")
                        for result in results)
        self.assertEqual(states, ["confirmed", ifc.LOCK_HELD],
                         f"two ticks at once: {results}")
        self.assertEqual(len(tracker.read_text(encoding="utf-8").splitlines()), 1,
                         "both ticks posted a comment")


class Guarded(Base):
    def test_a_closed_connection_is_a_documented_refusal(self):
        store = self.store()
        store.close()
        with self.assertRaises(ifc.InterfaceRefused):
            anchor.post(store, FakeTracker(), ISSUE, at=NOW, author=OWN)

    def test_an_adapter_timeout_is_a_documented_refusal(self):
        store = self.store()
        self.history(store)

        class Slow(FakeTracker):
            def read_comments(self, key):
                raise TimeoutError("the socket went away")

        with self.assertRaises(ifc.InterfaceRefused):
            self.post(store, Slow())
        self.assertEqual(store.connection().execute(
            "SELECT COUNT(*) FROM anchors").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
