#!/usr/bin/env python3
"""test_anchor_round2 — blocker B1 of review 2, and its should-fix list.

B1: the last posted head must come from the **tracker**, never from the local
`anchors` table; a missing or older local row is itself a reason to withhold and
page; and only comments by the configured own account count — one by another
author carrying our key is reported, not trusted.

Should-fix: an outage that wrote nothing must not leave a row that blocks every
later post; a changed row that was not re-chained, and an emptied log with anchor
rows, are withheld and paged rather than raised or reported "empty"; the post
refuses to run inside a caller's transaction; a body with two heads is refused.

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
    """A recorded tracker: comments by key, and the failures the cases need."""

    def __init__(self):
        self.comments = []
        self.writes = 0
        self.down = False
        self.lose_reply = False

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
        self.comments.append(ifc.Comment("c%d" % (len(self.comments) + 1),
                                         author, NOW, body, key))
        self.writes += 1
        return self.comments[-1]

    def read_comments(self, key):
        return list(self.comments)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bvh-anchor2-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def store(self, name="control.db"):
        made = ledger.Ledger.create(self.tmp / "state" / name, at=NOW)
        self.addCleanup(made.close)
        return made

    def history(self, store, rewritten=False, count=3):
        conn = store.connection()
        for number in range(1, count + 1):
            payload = {"rewritten": True} if rewritten and number == 2 else {}
            store.append(conn, ifc.Event(
                event_id="EV-%d" % number, kind="state", entity_type="ticket",
                entity_id="PROJ-1", at=NOW, payload=payload), number - 1)
        return store.chain_head(conn)

    def post(self, store, tracker, at=NOW, author=OWN):
        return anchor.post(store, tracker, ISSUE, at=at, author=author)

    def pages(self, store):
        return store.connection().execute(
            "SELECT COUNT(*) FROM events WHERE kind='page'").fetchone()[0]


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

    def test_the_configured_account_is_required(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            anchor.post(store, tracker, ISSUE, at=NOW, author=None)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
        self.assertEqual(tracker.writes, 0)
