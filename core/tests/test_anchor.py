#!/usr/bin/env python3
"""test_anchor — P02 acceptance item `led-1-anchor-prefix-rewrite-caught`.

LED-1 R22: before each post the governor reads the last posted head back from
the tracker and recomputes the chain up to it; a mismatch pages and nothing is
posted. The truth is what the tracker holds, not what the store says, so a
doctored store with a *self-consistent* chain is still caught: the test rebuilds
the history with one event rewritten and every later hash recomputed, copies the
anchor row forward the way a rewrite would, and shows the post withheld.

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


class FakeTracker:
    """A recorded tracker: comments by key, and one way to lose a reply."""

    def __init__(self):
        self.comments = []
        self.writes = 0
        self.lose_reply = False

    def comment(self, key, body, intent_key):
        comment_id = "c%d" % (len(self.comments) + 1)
        self.comments.append(ifc.Comment(comment_id, "governor-bot", NOW, body,
                                         intent_key))
        self.writes += 1
        if self.lose_reply:
            self.lose_reply = False
            raise ifc.InterfaceRefused("TrackerAdapter", "comment",
                                       ifc.ADAPTER_UNKNOWN,
                                       "the reply was lost after the write")
        return ifc.Delivery("written", remote_id=comment_id, key=intent_key)

    def read_comments(self, key):
        return list(self.comments)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-anchor-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def store(self, name="control.db"):
        path = self.tmp / "state" / name
        made = ledger.Ledger.create(path, at=NOW)
        self.addCleanup(made.close)
        return made

    def history(self, store, rewritten=False, count=3):
        conn = store.connection()
        for number in range(1, count + 1):
            payload = {}
            if rewritten and number == 2:
                payload = {"rewritten": True}
            store.append(conn, ifc.Event(
                event_id="EV-%d" % number, kind="state", entity_type="ticket",
                entity_id="PROJ-1", at=NOW, payload=payload), number - 1)
        return store.chain_head(conn)


class Rewrite(Base):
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
