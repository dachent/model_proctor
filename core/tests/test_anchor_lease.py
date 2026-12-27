#!/usr/bin/env python3
"""test_anchor_lease -- the tick's lease, its kill points, and the acceptance act.

Point 1 of round 3: no network call runs under the write lock. Point 2: a crash
or an outage needs no person. Point 4: the act sets aside exactly what it named.

Run: python -m unittest discover -s core/tests -v
"""
from anchor_kit import *  # noqa: F401,F403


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
        self.tamper(store, "UPDATE events SET payload='{\"x\":1}' "
                           "WHERE id='EV-2'")
        withheld = self.post(store, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld")
        self.assertEqual(withheld.deviations, (("broken_chain", "", 0, ""),))
        with self.assertRaises(ifc.InterfaceRefused):
            anchor.accept_restored(store, withheld, "the-owner", "please")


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


class LeaseRing(Base):
    """Point 1: no network call runs under the write lock."""

    def test_a_writer_is_never_blocked_by_the_tracker(self):
        store = self.store()
        self.history(store)

        class Slow(FakeTracker):
            def read_comments(self, key):
                time.sleep(1.2)
                return FakeTracker.read_comments(self, key)

            def comment(self, key, body, intent_key):
                time.sleep(1.2)
                return FakeTracker.comment(self, key, body, intent_key)

        out = {}

        def tick():
            own = ledger.Ledger.open(store.p)
            try:
                out["post"] = anchor.post(own, Slow(), ISSUE, at=NOW,
                                          author=OWN)
            finally:
                own.close()

        thread = threading.Thread(target=tick)
        thread.start()
        time.sleep(0.4)
        other = ledger.Ledger.open(store.p)
        self.addCleanup(other.close)
        waited = []
        for _ in range(8):
            started = time.time()
            self.add(other)          # a refusal would raise here
            waited.append(time.time() - started)
            time.sleep(0.1)
        thread.join(120)
        self.assertEqual(out["post"].state, "confirmed", out)
        # the rule is that the lock is not held for the length of the network
        # phase: every append lands (none is refused), most of them at once, and
        # they are spread across the tick rather than bunched after it
        self.assertEqual(len(waited), 8, "an append was refused during the tick")
        self.assertLess(sorted(waited)[len(waited) // 2], 0.5,
                        f"the usual append waited {sorted(waited)[4]:.2f} s: the "
                        f"lock is held across the tracker call")
        self.assertLess(sum(waited), 6.0,
                        f"the appends took {sum(waited):.2f} s in total")

    def test_the_lease_outlasts_the_three_calls_of_a_tick(self):
        self.assertGreater(anchor.ANCHOR_LEASE_SECONDS,
                           3 * anchor.ADAPTER_CALL_TIMEOUT_SECONDS,
                           "a tick still inside its timeout must not be reclaimed")


class KillPoints(Base):
    """Point 2: a real kill at each point of a tick needs no person."""

    def test_a_kill_at_every_point_of_a_tick_needs_no_person(self):
        worker = self.tmp / "killer.py"
        worker.write_text(KILLER, encoding="utf-8")
        for step in ("leased", "read", "claimed", "commented", "recorded"):
            with self.subTest(step=step):
                store = self.store("control-%s.db" % step)
                self.history(store)
                tracker_path = self.tmp / ("tracker-%s.jsonl" % step)
                killed = subprocess.run(
                    [sys.executable, str(worker), str(ROOT / "core"),
                     str(store.p), str(tracker_path), step],
                    capture_output=True, text=True, timeout=120)
                self.assertEqual(killed.returncode, 7,
                                 f"{step}: {killed.stderr}")
                # a tick while the dead one's lease may still be in force:
                # refused `lock_held`, never a second row by accident. (On a
                # loaded machine the second has already passed, and taking the
                # lease over is right.)
                try:
                    self.post(store, FileTracker(tracker_path), author="bot")
                except ifc.InterfaceRefused as caught:
                    self.assertEqual(caught.code, ifc.LOCK_HELD, step)
                self.assertEqual(
                    store.connection().execute(
                        "SELECT COUNT(*) FROM anchors WHERE state='withheld'"
                    ).fetchone()[0], 0,
                    f"{step}: a dead tick's lease must not withhold anything")
                time.sleep(1.05)         # past the lease's end
                tracker = FileTracker(tracker_path)
                result = self.post(store, tracker, author="bot")
                self.assertEqual(result.state, "confirmed", f"{step}: {result}")
                self.assertEqual(
                    store.connection().execute(
                        "SELECT COUNT(*) FROM anchors WHERE state='withheld'"
                    ).fetchone()[0], 0,
                    f"{step}: a kill must not need a person")
                self.assertEqual(len(store.connection().execute(
                    "SELECT * FROM anchors WHERE state='confirmed'").fetchall()),
                    len(tracker.read_comments(ISSUE)),
                    f"{step}: every comment has its confirmed row")


class ReadBackOutage(Base):
    """Point 2: the read-back alone fails; the next tick confirms, no person."""

    def test_a_read_back_outage_is_confirmed_at_the_next_tick(self):
        store = self.store()
        self.history(store)

        class BlindAfter(FakeTracker):
            blind = 0

            def read_comments(self, key):
                if self.writes and self.blind < 1:
                    self.blind += 1
                    raise TimeoutError("the socket went away")
                return FakeTracker.read_comments(self, key)

        tracker = BlindAfter()
        first = self.post(store, tracker)
        self.assertEqual(first.state, "posted", first)
        row = store.connection().execute(
            "SELECT state FROM anchors WHERE id=?", (first.anchor_id,)).fetchone()
        self.assertEqual(row[0], "posted")
        again = self.post(store, tracker)
        self.assertEqual(again.state, "confirmed", again)
        self.assertEqual(store.connection().execute(
            "SELECT COUNT(*) FROM anchors WHERE state='withheld'").fetchone()[0], 0,
            "an outage needed a person")


class Adapters(Base):
    def test_a_raw_adapter_error_leaves_the_row_posted(self):
        store = self.store()
        self.history(store)

        class Broken(FakeTracker):
            def comment(self, key, body, intent_key):
                raise RuntimeError("the adapter has a bug")

        result = self.post(store, Broken())
        self.assertIn(result.state, ("posted", "failed"), result)
        row = store.connection().execute(
            "SELECT state FROM anchors WHERE id=?", (result.anchor_id,)).fetchone()
        self.assertIn(row[0], ("posted", "failed"),
                      "a raw adapter error confirmed or left no row")


class Release(Base):
    """B1: a release that was refused is taken again by the next tick."""

    def test_a_refused_release_does_not_hold_the_lease_for_ever(self):
        store = self.store()
        self.history(store)
        real = lease_store.LeaseStore.release
        calls = []

        def busy_once(self_, *args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise ifc.InterfaceRefused("LeaseStore", "release",
                                           ifc.LOCK_HELD, "the store is busy")
            return real(self_, *args, **kwargs)

        tracker = FakeTracker()
        lease_store.LeaseStore.release = busy_once
        try:
            first = self.post(store, tracker)
        finally:
            lease_store.LeaseStore.release = real
        self.assertEqual(first.state, "confirmed", first)
        self.assertEqual(len(anchor._PENDING_RELEASES), 1,
                         "a refused release was forgotten")
        second = self.post(store, tracker)
        self.assertEqual(second.state, "confirmed", second)
        self.assertEqual(anchor._PENDING_RELEASES, [],
                         "the next tick did not take the lease back")


class Junk(Base):
    """B4: what the ledger cannot store must not stop the tick."""

    def test_a_foreign_comment_of_any_shape_is_reported_and_the_tick_goes_on(self):
        shapes = [ifc.Comment("f1", "mal", NOW, "x", "bvh:anchor-\ud83d"),
                  ifc.Comment("f1", "m\ud83d", NOW, "x", "bvh:anchor-1"),
                  ifc.Comment("f\0", "m\0", NOW, "x", "bvh:anchor-\0"),
                  ifc.Comment("f1", None, NOW, None, "bvh:anchor-1"),
                  ifc.Comment("", "m", NOW, None, "bvh:anchor-1"),
                  ifc.Comment("\ud83d", "m", NOW, None, "bvh:anchor-1")]
        for comment in shapes:
            with self.subTest(comment=repr(comment.comment_id)):
                store = self.store("junk-%d.db" % shapes.index(comment))
                self.history(store, count=2)
                tracker = FakeTracker()
                self.assertEqual(self.post(store, tracker).state, "confirmed")
                tracker.comments.append(comment)
                result = self.post(store, tracker)
                self.assertEqual(result.state, "confirmed", result)
                self.post(store, tracker)
                self.assertEqual(self.pages(store), 1,
                                 "the foreign comment was not reported once")

    def test_an_own_seq_that_is_not_one_to_eighteen_digits_is_unparsable(self):
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        first = self.post(store, tracker)
        self.assertEqual(first.state, "confirmed")
        comment = tracker.comments[0]
        tracker.comments[0] = dataclasses.replace(
            comment, body=comment.body.replace("seq 3", "seq " + "9" * 19))
        result = self.post(store, tracker)
        self.assertEqual(result.state, "withheld", result)
        self.assertIn("four lines", result.detail)
        self.assertEqual(self.pages(store), 1)


class OtherAuthor(Base):
    """S2: our id under another name is a refusal, not a second post."""

    def test_three_ticks_post_one_comment_and_the_right_author_confirms_it(self):
        """S2: each later tick refuses on the same key, and posts nothing."""
        store = self.store()
        self.history(store)

        class Renaming(FakeTracker):
            def comment(self, key, body, intent_key):
                delivery = FakeTracker.comment(self, key, body, intent_key)
                self.comments[-1] = dataclasses.replace(
                    self.comments[-1], author_id="somebody-else")
                return delivery

        tracker = Renaming()
        for tick in range(3):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.post(store, tracker)
            self.assertIn("somebody-else", str(caught.exception))
            self.assertIn(OWN, str(caught.exception))
        self.assertEqual(len(tracker.comments), 1,
                         f"a tick posted again: {len(tracker.comments)} comments")
        # the author is configured right: the next tick confirms that comment
        tracker.__class__ = FakeTracker
        tracker.author = "somebody-else"
        result = self.post(store, tracker, author="somebody-else")
        self.assertEqual(result.state, "confirmed", result)
        rows = [tuple(one) for one in store.connection().execute(
            "SELECT state, posted_readback FROM anchors ORDER BY rowid")]
        self.assertEqual(rows[0], ("confirmed", tracker.comments[0].comment_id),
                         "the comment that was refused is not confirmed")
        self.assertEqual(len(tracker.comments), 2,
                         "the corrected tick posted the next head")

    def test_a_stranger_copying_a_posted_key_does_not_stop_the_anchor(self):
        """Round 5: our own comment is there, so the copy is only a report."""
        store = self.store()
        self.history(store)

        class BlindAfter(FakeTracker):
            blind = 0

            def read_comments(self, key):
                if self.writes and self.blind < 1:
                    self.blind += 1
                    raise TimeoutError("the read-back went away")
                return FakeTracker.read_comments(self, key)

        tracker = BlindAfter()
        first = self.post(store, tracker)
        self.assertEqual(first.state, "posted", first)
        # a stranger copies the key of the row that is still `posted`
        tracker.add(anchor.body_for(first.anchor_id, first.seq, first.head),
                    "bvh:" + first.anchor_id, author=OTHER)
        result = self.post(store, tracker)
        self.assertEqual(result.state, "confirmed", result)
        row = store.connection().execute(
            "SELECT state FROM anchors WHERE id=?", (first.anchor_id,)).fetchone()
        self.assertEqual(row[0], "confirmed", "our own comment was not confirmed")
        self.assertEqual(self.pages(store), 1,
                         "the stranger's copy was not reported")

    def test_a_copy_of_a_confirmed_key_does_not_stop_the_anchor(self):
        """The other half of S2: a confirmed row is not a block."""
        store = self.store()
        self.history(store)
        tracker = FakeTracker()
        first = self.post(store, tracker)
        self.assertEqual(first.state, "confirmed")
        tracker.add(anchor.body_for(first.anchor_id, first.seq, first.head),
                    "bvh:" + first.anchor_id, author=OTHER)
        written = tracker.writes
        result = self.post(store, tracker)
        self.assertEqual(result.state, "confirmed", result)
        self.assertEqual(tracker.writes, written + 1, "the anchor stopped")

    def test_our_comment_id_under_another_author_refuses_and_posts_nothing(self):
        store = self.store()
        self.history(store)

        class Renaming(FakeTracker):
            def comment(self, key, body, intent_key):
                delivery = FakeTracker.comment(self, key, body, intent_key)
                self.comments[-1] = dataclasses.replace(
                    self.comments[-1], author_id="somebody-else")
                return delivery

        tracker = Renaming()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.post(store, tracker)
        detail = str(caught.exception)
        self.assertIn("somebody-else", detail)
        self.assertIn(OWN, detail)
        self.assertEqual(len(tracker.comments), 1, "the head was posted twice")
        row = store.connection().execute("SELECT state FROM anchors").fetchall()
        self.assertEqual([tuple(one) for one in row], [("failed",)])


class Subset(Base):
    """Point 4: the act covers what it named, and nothing else."""

    def repair(self, store, tracker, withheld):
        """Put every deviating comment back in line, one at a time."""
        for index, comment in enumerate(list(tracker.comments)):
            parsed = anchor.parse_body(comment.body)
            if parsed is None:
                continue
            head = store.recompute_chain(store.connection(), parsed[1])
            tracker.comments[index] = dataclasses.replace(
                comment, body=anchor.body_for(parsed[0], parsed[1], head))

    def test_a_repaired_deviation_stays_set_aside(self):
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld", withheld)
        anchor.accept_restored(restored, withheld, "the-owner", "keep it")
        self.assertEqual(self.post(restored, tracker, at=LATER).state,
                         "confirmed")
        self.repair(restored, tracker, withheld)
        result = self.post(restored, tracker, at=LATER)
        self.assertEqual(result.state, "confirmed",
                         f"a repaired deviation withheld again: {result}")

    def test_an_act_that_named_more_still_covers_what_is_there(self):
        """The list is a set of things to set aside, not an exact match."""
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        self.assertEqual(withheld.state, "withheld", withheld)
        extra = ("mismatch", "anchor-0-0", 1, "b" * 64)
        anchor.accept_restored(restored, withheld._replace(
            deviations=withheld.deviations + (extra,)), "the-owner", "keep it")
        result = self.post(restored, tracker, at=LATER)
        self.assertEqual(result.state, "confirmed", result)

    def test_a_new_deviation_after_the_act_withholds(self):
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        anchor.accept_restored(restored, withheld, "the-owner", "keep it")
        self.assertEqual(self.post(restored, tracker, at=LATER).state,
                         "confirmed")
        tracker.add(anchor.body_for("anchor-55-5", 55, "b" * 64),
                    "bvh:anchor-55-5", author=OWN)
        result = self.post(restored, tracker, at=LATER)
        self.assertEqual(result.state, "withheld", result)

    def test_the_act_is_named_in_one_comment_only(self):
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        anchor.accept_restored(restored, withheld, "the-owner", "keep it")
        self.assertEqual(self.post(restored, tracker, at=LATER).state,
                         "confirmed")
        self.assertIn("acceptance ", tracker.comments[-1].body)
        for _ in range(2):
            self.add(restored)
            self.assertEqual(self.post(restored, tracker, at=LATER).state,
                             "confirmed")
            self.assertNotIn("acceptance ", tracker.comments[-1].body,
                             "the act is named once, not for ever")

    def test_a_malformed_list_is_refused(self):
        restored, tracker = self.restored_pair()
        withheld = self.post(restored, tracker, at=LATER)
        for junk in ((1, 2), [("mismatch", "a", "3", "b")],
                     [("nonsense", "a", 1, "b")]):
            with self.subTest(junk=junk):
                with self.assertRaises(ifc.InterfaceRefused) as caught:
                    anchor.accept_restored(
                        restored, withheld._replace(deviations=junk),
                        "the-owner", "keep it")
                self.assertEqual(caught.exception.code, ifc.REQUEST_INVALID)


if __name__ == "__main__":
    unittest.main()
