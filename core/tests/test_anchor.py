#!/usr/bin/env python3
"""test_anchor -- the anchor's tick: the rewritten prefix and the tracker's truth.

LED-1 R22: the anchor is the part of the chain that lives outside this machine,
so before each post the governor reads every anchor comment of the configured own
account back from the tracker, recomputes the local chain once, and requires each
comment to agree with it at the sequence number the comment states.

The lease, the kill points and the acceptance act are in `test_anchor_lease.py`.

Run: python -m unittest discover -s core/tests -v
"""
from anchor_kit import *  # noqa: F401,F403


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

    def test_a_store_with_no_local_anchor_row_needs_no_person(self):
        original = self.store("original.db")
        self.history(original)
        tracker = FakeTracker()
        first = self.post(original, tracker)
        self.assertEqual(first.state, "confirmed")
        # the same log in a store whose anchors table was emptied: the tracker's
        # comment matches the chain at its seq, so the history is confirmed and
        # the next head is posted — a crash needs no person (round 3, point 2)
        bare = self.store("bare.db")
        seq, head = self.history(bare)
        self.assertEqual(head, first.head)
        again = self.post(bare, tracker, at=LATER)
        self.assertEqual(again.state, "confirmed", again)
        self.assertEqual(self.pages(bare), 0, "a matching comment is no deviation")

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
        self.assertIn("names head", withheld.detail)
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
        self.tamper(store, "UPDATE events SET payload='{\"x\":1}' "
                           "WHERE id='EV-2'")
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
        self.tamper(store, "DELETE FROM events")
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
        self.tamper(store, "UPDATE events SET actor='evil' WHERE seq=2")
        guards = self.guard_sql(store, "events_no_update", "events_guard_upd")
        self.lift(store, "events_no_update", "events_guard_upd")
        previous = None
        for row in conn.execute("SELECT * FROM events ORDER BY seq").fetchall():
            values = {name: row[name] for name in ledger.INSERT_COLUMNS}
            link = row["prev_hash"] if previous is None else previous
            head = ledger.chain_hash(link, values)
            conn.execute("UPDATE events SET prev_hash=?, chain_hash=? WHERE seq=?",
                         (link, head, row["seq"]))
            previous = head
        self.restore(store, guards)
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
        self.assertEqual(first.state, "posted")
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
        self.tamper(store, "DELETE FROM events")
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
        guards = self.guard_sql(store, "anchors_guard_upd")
        self.lift(store, "anchors_guard_upd")
        conn.execute("UPDATE anchors SET chain_head=? WHERE id=?",
                     ("f" * 64, first.anchor_id))
        self.restore(store, guards)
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
        self.assertEqual(failed.state, "posted")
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
        self.assertEqual(self.post(store, tracker, at=LATER).state, "posted")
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
        path = store.p
        self.forget_leases()
        store.close()
        backup.restore(backup_path, path, at=NOW, replace=True)
        store = ledger.Ledger.open(path)
        store.p = path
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

    def test_a_write_that_is_not_readable_is_posted_and_settled_later(self):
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
        self.assertEqual(row[0], "posted",
                         "not visible yet must stay posted for the next tick")
        # ... and the next tick settles it as not posted and posts again
        tracker = FakeTracker()
        again = self.post(store, tracker, at=LATER)
        self.assertEqual(again.state, "confirmed", again)
        self.assertEqual(tracker.writes, 1)


class Keys(Base):
    """Point 3: only own anchor comments are read at all."""

    def test_a_foreign_anchor_key_is_reported_and_never_trusted(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        tracker.add(anchor.body_for("anchor-77-7", 99, "a" * 64),
                    "bvh:anchor-77-7", author=OTHER)
        written = tracker.writes
        result = self.post(store, tracker)
        self.assertEqual(result.state, "confirmed", result)
        self.assertEqual(tracker.writes, written + 1, "the post goes on")
        self.assertEqual(self.pages(store), 1, "reported once")

    def test_an_ordinary_remote_write_comment_is_not_read(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        self.assertEqual(self.post(store, tracker).state, "confirmed")
        tracker.add("state DONE", "bvh:rw-1")
        tracker.add("not a body at all", "bvh:other")
        result = self.post(store, tracker)
        self.assertEqual(result.state, "confirmed", result)
        self.assertEqual(self.pages(store), 0, "a bvh:rw- comment is not ours")


class Settle(Base):
    """The two mutants of round 3: a settled row, and a late differing comment."""

    def test_a_posted_row_whose_comment_never_lands_is_settled_failed(self):
        store = self.store()
        self.history(store)

        class Vanishing(FakeTracker):
            def comment(self, key, body, intent_key):
                self.writes += 1
                return ifc.Delivery("written", remote_id="c-lost", key=intent_key)

            def read_comments(self, key):
                if self.writes:
                    raise TimeoutError("the read-back went away")
                return FakeTracker.read_comments(self, key)

        first = self.post(store, Vanishing())
        self.assertEqual(first.state, "posted", first)
        tracker = FakeTracker()
        second = self.post(store, tracker)
        self.assertEqual(second.state, "confirmed", second)
        row = store.connection().execute(
            "SELECT state FROM anchors WHERE id=?", (first.anchor_id,)).fetchone()
        self.assertEqual(row[0], "failed", "a posted row was never settled")

    def test_a_comment_for_a_posted_row_with_another_head_withholds(self):
        store = self.store()
        self.history(store)

        class Blind(FakeTracker):
            def comment(self, key, body, intent_key):
                self.writes += 1
                return ifc.Delivery("written", remote_id="c-x", key=intent_key)

            def read_comments(self, key):
                if self.writes:
                    raise TimeoutError("the read-back went away")
                return FakeTracker.read_comments(self, key)

        first = self.post(store, Blind())
        self.assertEqual(first.state, "posted", first)
        tracker = FakeTracker()
        tracker.add(anchor.body_for(first.anchor_id, first.seq, "e" * 64),
                    "bvh:" + first.anchor_id, author=OWN)
        second = self.post(store, tracker)
        self.assertEqual(second.state, "withheld", second)
        self.assertIn("names head", second.detail)



if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
