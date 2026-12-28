"""Status from the store's own tables, ETA from finished runs, evidence by hash."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import state_schema  # noqa: E402
import views  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="views-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir()
        (self.root / "spool").mkdir()
        self.ledger = ledger_module.Ledger.create(self.root / "control.db")
        self.addCleanup(self.ledger.close)
        self.conn = self.ledger.connection()

    def row(self, answer, name):
        return next(one for one in answer["rows"] if one["name"] == name)

    def tick(self, at="2026-12-25T10:00:00", revision="abc123"):
        self.ledger.append(self.conn, ifc.Event(
            event_id="tick:1:record", kind="state", entity_type="tick",
            entity_id="1", at=at, payload={"release_revision": revision}), 0)

    def ticket(self, key="TIKE-1"):
        self.ledger.create_ticket(self.conn, key, "fixture",
                                  at="2026-12-25T09:00:00")
        return key


class Status(Base):
    def test_a_figure_nobody_records_is_not_recorded_not_unreadable(self):
        self.tick()
        answer = views.status(self.root, now="2026-12-25T10:00:30")
        tick = self.row(answer, "last_tick")
        self.assertEqual(tick["state"], "OK")
        for name in ("tracker_read", "restriction_read"):
            self.assertEqual(self.row(answer, name)["state"], "NOT_RECORDED")
            self.assertTrue(self.row(answer, name)["step"])
        # a count is a reading only when the store says it was read: this
        # fixture writes one hand-made tick event, no `governor_start` /
        # `governor_restart` row and no `code_host_429_read`, so nothing
        # recorded either count and neither reads as a zero nobody wrote. A real
        # governor's tick records both (`gov/upkeep.figures`: its own process
        # row, and the rate-limit reading zero included), and there the count is
        # OK 0 — test_ops_b_doctor's real store holds that case.
        for name in ("governor_restarts", "code_host_429"):
            self.assertEqual(self.row(answer, name)["state"], "NOT_RECORDED")
            self.assertTrue(self.row(answer, name)["module"], name)
        self.assertEqual(self.row(answer, "backup")["state"], "NOT_RECORDED")
        self.assertEqual(self.row(answer, "usage")["state"], "NOT_RECORDED")
        self.assertEqual(self.row(answer, "wal_bytes")["state"], "OK")
        text = views.render_status(answer)
        self.assertIn("NOT_RECORDED", text)
        self.assertNotIn("last completed tick: UNREADABLE", text)

    def test_an_missing_store_is_unreadable_in_every_figure(self):
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        answer = views.status(empty, now="2026-12-25T10:00:00")
        self.assertTrue(all(one["state"] == "UNREADABLE"
                            for one in answer["rows"]))
        self.assertIn("UNREADABLE", views.render_status(answer))

    def test_the_store_tables_are_read_where_they_are(self):
        self.tick()
        self.ticket()
        self.conn.execute(
            "INSERT INTO backups(id, at, path, sha256, bytes, integrity_ok) "
            "VALUES('b1','2026-12-25T09:30:00','x',?,10,1)", ("a" * 64,))
        self.conn.execute(
            "INSERT INTO usage(id, scope, usage_state, reported_at, source, input_tokens) "
            "VALUES('u1','lane','reported','2026-12-25T09:40:00','host',10)")
        self.conn.commit()
        answer = views.status(self.root, now="2026-12-25T10:00:00")
        self.assertEqual(self.row(answer, "backup")["state"], "OK")
        self.assertEqual(self.row(answer, "usage")["state"], "OK")
        self.assertEqual(self.row(answer, "tickets")["value"], 1)

    def test_a_stale_reading_is_stale_with_its_bound(self):
        self.tick(at="2026-12-25T08:00:00")
        answer = views.status(self.root, now="2026-12-25T10:00:00")
        self.assertEqual(self.row(answer, "last_tick")["state"], "STALE")
        self.assertIn("older than 60s", self.row(answer, "last_tick")["why"])

    def _fill(self, count=2000):
        """Enough rows that a status statement crosses SQLite's 1000-step mark."""
        self.conn.executemany(
            "INSERT INTO events(id, seq, at, kind, entity_type, entity_id) "
            "VALUES(?, ?, '2026-12-25T09:30:00', 'state', 'filler', ?)",
            [("filler-%d" % index, 1000 + index, "t-%d" % index)
             for index in range(count)])
        self.conn.commit()

    def _stalled(self, mode="always"):
        """A `wal.time` whose clock is 100 s past the bound: a stalled machine, no sleep.

        `always` stalls every read (monotonic climbs 100 s per read), `once`
        stalls only the first: two calls at 0 then everything at 100.
        """
        wal_module = views._wal_module()
        calls = {"n": 0}

        class Stalled:
            def monotonic(self):
                calls["n"] += 1
                if mode == "once":
                    return 100.0 if calls["n"] >= 2 else 0.0
                return 100.0 * ((calls["n"] - 1) // 2)

            def time(self):
                return 0.0

        real = wal_module.time
        self.addCleanup(setattr, wal_module, "time", real)
        wal_module.time = Stalled()
        return calls

    def test_a_read_cut_by_its_bound_names_the_bound_and_the_seconds(self):
        """S3-O20: the answer says which bound cut it and how long it ran.

        The package runs saw the first read of a fresh store come back
        UNREADABLE with `why == "interrupted"` — SQLite's own word for the
        progress handler's abort, stripped of the bound that caused it.
        """
        self.tick()
        self._fill()
        self._stalled("always")
        answer = views.status(self.root, now="2026-12-25T10:00:30")
        tick = self.row(answer, "last_tick")
        self.assertEqual(tick["state"], "UNREADABLE", tick)
        why = tick.get("why") or ""
        self.assertNotEqual(why, "interrupted",
                            "the bound's cut is named, not SQLite's word")
        self.assertIn("bound of 5s", why)
        self.assertIn("after 100", why)

    def test_a_stalled_read_is_tried_once_again_in_a_fresh_transaction(self):
        """S3-O20: one stalled read is not the status; a second is tried once."""
        self.tick()
        self._fill()
        self._stalled("once")
        answer = views.status(self.root, now="2026-12-25T10:00:30")
        tick = self.row(answer, "last_tick")
        self.assertEqual(tick["state"], "OK",
                         "a stalled first read left the status unreadable: %s"
                         % (tick,))

    def test_a_reread_names_the_cut_and_the_doctor_stays_readable(self):
        """S3-O20: the second read does not hide the first (reread, one line)."""
        self.tick()
        self._fill()
        quiet = views.status(self.root, now="2026-12-25T10:00:30")
        self.assertIsNone(quiet.get("reread"),
                          "a read that was not cut carries no reread")
        self._stalled("once")
        answer = views.status(self.root, now="2026-12-25T10:00:30")
        reread = answer.get("reread") or ""
        self.assertIn("bound of 5s", reread)
        self.assertIn("after 100", reread)
        self.assertEqual(self.row(answer, "last_tick")["state"], "OK")
        self.assertIn("REREAD", views.render_status(answer))
        import ops
        self._stalled("once")                 # the doctor's own read stalls once
        body = ops.doctor(self.root, now="2026-12-25T10:00:30")
        self.assertEqual(body.get("reread"), reread)
        self.assertTrue([one for one in body["rows"]
                         if one["name"] == "last_tick"
                         and one["state"] == views.OK], body["rows"][:3])
        self.assertIn("REREAD", views.render_status(body["status"]))

    def test_every_shipped_store_read_is_bounded(self):
        """M3 (neon finding 10a): lanes, eta and evidence go through the reader.

        Each is a shipped read of `control.db`; before this they opened a raw
        connection and held a read transaction with no bound at all.
        """
        self.tick()
        self._stalled("always")
        now = views._now("2026-12-25T10:00:30")
        db = self.root / "control.db"
        for name, call in (
                ("lanes", lambda: views.lanes(db, now)),
                ("eta", lambda: views.eta(self.root, 3)),
                ("evidence", lambda: views.evidence(self.root))):
            with self.assertRaises(views.ViewRefused) as caught:
                call()
            self.assertEqual(caught.exception.code, "store_unreadable", name)
            self.assertIn("cut by its bound of 5s",
                          caught.exception.detail, name)

    def test_a_refused_later_part_does_not_erase_the_reread(self):
        """M3 (neon finding 10b): a cut first read stays stated when lanes() fails."""
        self.tick()
        self.conn.execute("DROP TABLE sessions")
        self.conn.commit()
        self._stalled("once")
        answer = views.status(self.root, now="2026-12-25T10:00:30")
        self.assertEqual(answer["snapshot"]["reason"], "store_unreadable",
                         answer["snapshot"])
        self.assertIn("bound of 5s", answer.get("reread") or "")

    # -- LED-4#0 r27: the shared login has a row of its own -----------------
    def shared(self):
        """A reconcile whose answer names the shared-login state."""
        self.ledger.append(self.conn, ifc.Event(
            event_id="spool_request:shared-1", kind="state",
            entity_type="spool_request", entity_id="shared-1",
            at="2026-12-25T10:00:00",
            payload={"verb": "reconcile", "answer": {"found": [
                {"key": "", "ticket": "", "remote_id": "",
                 "why": "comment:owner-account",
                 "detail": "not checked: the harness writes with the owner's "
                           "account"}]}}), 0)

    def owner_figure(self, state="not_configured", why="no owner is named"):
        self.ledger.append(self.conn, ifc.Event(
            event_id="owner_account:1", kind="note",
            entity_type="owner_account", entity_id="accounts",
            at="2026-12-25T10:00:00", payload={"state": state, "why": why}), 0)

    def doctor(self):
        import ops
        return ops.doctor(str(self.root), now="2026-12-25T10:00:30")

    def test_a_shared_login_is_a_row_of_its_own_and_the_doctor_names_it(self):
        self.tick()
        self.owner_figure(state="fresh", why="nothing written yet")
        self.shared()
        body = self.doctor()
        row = self.row(body["status"], "owner_shared")
        self.assertEqual(row["state"], views.UNKNOWN, row)
        self.assertIn("writes with the owner's account", row.get("why") or "")
        exempt = {one["name"]: one["reason"] for one in body["exempt"]}
        self.assertIn("owner_shared", exempt, exempt)
        names = [one["name"] for one in body["not_clean"]]
        self.assertNotIn("owner_shared", names, body["not_clean"])
        # the owner's own verdict is untouched by the shared row
        self.assertEqual(self.row(body["status"], "owner_account")["state"],
                         views.OK)
        self.assertNotIn("owner_account", names, body["not_clean"])

    def test_an_owner_account_that_is_not_configured_keeps_the_doctor_red(self):
        self.tick()
        self.owner_figure()
        body = self.doctor()
        names = [one["name"] for one in body["not_clean"]]
        self.assertIn("owner_account", names, body["not_clean"])
        self.assertNotIn("owner_account",
                         [one["name"] for one in body["exempt"]])

    def test_a_shared_login_and_a_missing_owner_are_both_stated_and_red(self):
        self.tick()
        self.owner_figure()
        self.shared()
        body = self.doctor()
        names = [one["name"] for one in body["not_clean"]]
        self.assertIn("owner_account", names, body["not_clean"])
        self.assertNotIn("owner_shared", names, body["not_clean"])



    def test_the_last_hour_counts_and_outcome_unknown_are_exact(self):
        from datetime import datetime, timedelta

        now = datetime.utcnow()
        fresh = now.strftime("%Y-%m-%dT%H:%M:%S")
        old = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S")
        for number, stamp, state in ((1, fresh, "OUTCOME_UNKNOWN"),
                                     (2, fresh, "INTENDED"),
                                     (3, old, "INTENDED")):
            self.conn.execute(
                "INSERT INTO remote_write_intents(intent_id, key, kind, state, "
                "target, key_placement, body_hash, created_by, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                ("i%d" % number, "bvh:%d" % number, "comment", state, "t",
                 "body", "a" * 64, "governor", stamp))
        self.conn.commit()
        answer = views.status(self.root, now=now.isoformat())
        rows = {one["name"]: one for one in answer["rows"]}
        self.assertEqual(rows["outcome_unknown"]["value"], 1)
        self.assertEqual(rows["code_host_requests"]["value"], 2)
        self.assertIn("read ", views.render_status(answer))

    def test_the_spool_folder_is_the_one_named_not_state_slash_spool(self):
        other = Path(self.tmp.name) / "other-spool"
        other.mkdir()
        answer = views.status(self.root, now="2026-12-25T10:00:00",
                              spool_root=other)
        rows = {one["name"]: one for one in answer["rows"]}
        self.assertEqual(rows["spool_oldest"]["state"], "OK")
        (self.root / "spool").rmdir()
        answer = views.status(self.root, now="2026-12-25T10:00:00")
        rows = {one["name"]: one for one in answer["rows"]}
        self.assertEqual(rows["spool_oldest"]["state"], "UNREADABLE")


class Eta(Base):
    def test_eta_comes_from_finished_runs_and_has_no_file_basis(self):
        empty = views.eta(self.root, 2)
        self.assertFalse(empty["shown"])
        self.assertIn("not shown", views.render_eta(empty))
        self.ticket()
        rows = (("r1", "2026-12-25T08:00:00", "2026-12-25T08:01:40"),
                ("r2", "2026-12-25T08:10:00", "2026-12-25T08:13:20"),
                ("r3", None, None))
        for number, start, end in rows:
            self.conn.execute(
                "INSERT INTO runs(id, ticket_key, attempt_no, state, created_at, "
                "started_at, ended_at) VALUES(?,?,?,?,?,?,?)",
                (number, "TIKE-1", int(number[1:]), "COMPLETE",
                 "2026-12-25T07:00:00", start, end))
        self.conn.commit()
        answer = views.eta(self.root, 2, now="2026-12-25T10:00:00")
        self.assertTrue(answer["shown"])
        self.assertEqual(answer["basis"]["n"], 2)
        self.assertEqual(answer["basis"]["median_seconds"], 150)
        self.assertEqual(answer["estimate_seconds"], 300)
        text = views.render_eta(answer, actual_seconds=400)
        self.assertIn("median 150s", text)
        self.assertIn("error", text)


class Tracker(unittest.TestCase):
    def test_the_board_shows_the_ledger_state_and_flags_divergence(self):
        ledger = [{"ticket": "TIKE-1", "state": "CODING"},
                  {"ticket": "TIKE-2", "state": "VERIFY"}]
        tracker = [{"ticket": "TIKE-1", "state": "DONE"},
                   {"ticket": "TIKE-2", "state": "VERIFY"}]
        answer = views.tracker_view(ledger, tracker)
        self.assertEqual(answer["divergent"], ["TIKE-1"])
        self.assertIn("TIKE-1: ledger=CODING tracker=DONE DIVERGENT",
                      views.render_tracker(answer))

    def test_a_missing_tracker_row_is_divergent(self):
        answer = views.tracker_view([{"ticket": "TIKE-1", "state": "CODING"}],
                                    [])
        self.assertTrue(answer["entries"][0]["divergent"])


class Evidence(Base):
    def test_evidence_lists_asks_and_verdicts_by_id_and_hash(self):
        self.ledger.append(self.conn, ifc.Event(
            event_id="ask:q-1:abc", kind="note", entity_type="ask",
            entity_id="TIKE-1", at="2026-12-25T09:00:00",
            payload={"text_hash": "b" * 64}), 0)
        self.ledger.append(self.conn, ifc.Event(
            event_id="verdict:1", kind="note", entity_type="verdict",
            entity_id="TIKE-1", at="2026-12-25T09:10:00",
            payload={"artifact_hash": "c" * 64}), 0)
        answer = views.evidence(self.root)
        self.assertEqual(answer["asks"][0]["id"], "ask:q-1:abc")
        self.assertEqual(answer["asks"][0]["text_hash"], "b" * 64)
        self.assertEqual(answer["verdicts"][0]["hash"], "c" * 64)
        self.assertEqual(answer["receipts"], [])


class Shipped(Base):
    def test_the_cli_renders_status_and_eta_from_the_store(self):
        ledger = ledger_module.Ledger.create(self.root / "control.db")
        ledger.append(ledger.connection(), ifc.Event(
            event_id="tick:1:record", kind="state", entity_type="tick",
            entity_id="1", at="2026-12-25T10:00:00",
            payload={"release_revision": "abc"}), 0)
        ledger.close()
        done = run_module("views.py", "status", "--state", str(self.root),
                          "--now", "2026-12-25T10:00:30")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("last completed tick: abc", done.stdout)
        done = run_module("views.py", "eta", "--state", str(self.root),
                          "--remaining", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("not shown", done.stdout)


if __name__ == "__main__":
    unittest.main()
