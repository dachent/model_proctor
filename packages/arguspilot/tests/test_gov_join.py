#!/usr/bin/env python3
"""The join's repairs (S7b-1's J3/J4 and the review's K1-K5), red before.

Each class is one finding the lead's review of S7b-2 named; on the joined head
before the repair every test here fails, and the log beside the lane's report
shows it:

* K1 — a condition's page key carries the episode: the rule's key the last cold
  beat, the governor's own the condition's occurrence.
* K2 — a provider failure counts only since the lane's last well-ended turn,
  and a hold ends when a later turn ends well or new input arrives; the hold is
  named in the tick record.
* K3 — an unreadable slot is busy, and named in `provider_source`.
* K4 — a just-started session whose turn the host does not show is busy, so the
  cap cannot be passed in the tick after a start.
* K5 — the beat's tracker read is throttled from the store, not every tick.
* J4 — the config's optional keys and the code's readers are one list (ast).
* J3 — a heartbeat that cannot be written names itself and never fails a tick
  (in `test_gov_heartbeat.py`).

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_join.py" -v
"""
import ast
import hashlib
import json
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
_REPO = _HERE.parents[1]
_GOV = _HERE.parent / "gov"

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import deadman  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402
import pages  # noqa: E402
import reasons  # noqa: E402
import tick  # noqa: E402

TICKET = gov_kit.adapter_doubles.TICKET
LANE = "s7a/lane-a"


class Comment:
    def __init__(self, body, key, comment_id="c-1", at="2026-12-24T00:00:00"):
        self.comment_id = comment_id
        self.body = body
        self.key = key
        self.at = at


def beat_comment(epoch, comment_id="beat"):
    return Comment(deadman.heartbeat_body(epoch), "bvh:heartbeat:%.3f" % epoch,
                   comment_id=comment_id)


def rule():
    return deadman.rule_definition(heartbeat_ticket="PROJ-2",
                                   page_ticket=TICKET)


def _target(key, lane, ticket=TICKET):
    body = dict(gov_kit.TARGET)
    body.update(key=key, lane=lane, tracker_ticket=ticket, repo="example/" + key)
    return body


class K1RuleEpisode(GovCase):
    """K1: a beat that came back and stopped again is a new page."""

    def test_a_returning_stall_is_a_new_episode(self):
        sent = []

        def deliver(payload):
            sent.append(payload)
            return {"comment_id": "p-%d" % len(sent)}

        def read_back(comment_id):
            return {"id": comment_id}

        first_beat = 1_798_000_000.0
        comments = [beat_comment(first_beat)]
        first = deadman.run_rule(rule(), at=first_beat + 1000,
                                 comments=comments, deliver=deliver,
                                 read_back=read_back)
        self.assertEqual(first["decision"]["page"], deadman.PAGE_STALE)
        self.assertEqual(len(sent), 1)
        # the beat comes back and stops again: the tracker still holds page one
        second_beat = first_beat + 5000
        second = deadman.run_rule(
            rule(), at=second_beat + 1000,
            comments=comments + [beat_comment(second_beat, "beat-2")],
            deliver=deliver, read_back=read_back,
            known=lambda key: ({"remote_id": "p-1"} if key == first["page"]["key"] else None))
        self.assertEqual(len(sent), 2,
                         "a returned stall sent no second page: %s"
                         % (second.get("page"),))
        self.assertNotEqual(second["page"]["key"], first["page"]["key"],
                            "the second episode kept the first episode's key")
        # and the same episode after the rule's state is lost is still one page
        cold = deadman.run_rule(
            rule(), at=second_beat + 1200,
            comments=comments + [beat_comment(second_beat, "beat-2")],
            deliver=deliver, read_back=read_back,
            known=lambda key: ({"remote_id": "p-2"} if key == second["page"]["key"] else None))
        self.assertIn("skipped", cold["page"])
        self.assertEqual(len(sent), 2)


class K1Occurrence(GovCase):
    """K1: a condition that closes and comes back is a new page."""

    def test_the_second_occurrence_has_its_own_key(self):
        governor = self.governor()
        store = governor.store()
        digest = "a" * 64
        first = pages.open_condition(store, self.conn, "probe", digest,
                                     at=governor.now())
        self.assertEqual(first["occurrence"], 1)
        pages.clear_conditions(store, self.conn, set(),
                               at=governor.now())
        again = pages.open_condition(store, self.conn, "probe", digest,
                                     at=governor.now())
        self.assertEqual(again["occurrence"], 2)
        self.assertNotEqual(again["key"], first["key"],
                            "the returning condition kept the first key")

    def test_a_returning_condition_posts_a_second_page(self):
        governor = self.governor()
        store = governor.store()
        tracker = governor.tracker
        writer = governor.writer()
        digest = "b" * 64
        text = "a condition that clears and comes back"
        first = pages.open_condition(store, self.conn, "probe", digest,
                                     at=governor.now())
        one = pages.page(store, self.conn, writer, tracker, ticket=TICKET,
                         key=first["key"], code="probe", text=text,
                         at=governor.now(), state_root=self.roots.state)
        self.assertEqual(one.state, "delivered")
        pages.clear_conditions(store, self.conn, set(),
                               at=governor.now())
        again = pages.open_condition(store, self.conn, "probe", digest,
                                     at=governor.now())
        two = pages.page(store, self.conn, writer, tracker, ticket=TICKET,
                         key=again["key"], code="probe", text=text,
                         at=governor.now(), state_root=self.roots.state)
        self.assertEqual(two.state, "delivered")
        pages_sent = [one for one in
                      governor._raw_tracker.comments.get(TICKET, ())
                      if "bvh:page:probe" in str(one.body)]
        self.assertEqual(len(pages_sent), 2,
                         "the returning condition sent %d page(s)"
                         % len(pages_sent))


class K2Provider(GovCase):
    """K2: attempts since the last well-ended turn; a hold has an end."""

    def _fail(self, governor, sid, status=429):
        governor.host.fake.finish(
            sid, "completed",
            error={"status_code": status, "message": "the provider said no",
                   "code": "rate_limited" if status == 429 else "unauthorized"})

    def test_one_old_failure_does_not_make_today_s_first_a_second(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self._fail(governor, sid, 429)
        first = self.tick(governor)            # the one retry of that turn
        self.assertTrue([one for one in first.dispatch["woken"]
                         if one.get("reason") == "provider_error"], first.dispatch)
        governor.host.fake.finish(sid, "completed")     # a later turn ends well
        self.tick(governor)                      # it wakes the lane again
        self._fail(governor, sid, 429)          # today's first 429
        report = self.tick(governor)
        held = [one for one in report.dispatch["no_start"]
                if one.get("state") == "held"]
        self.assertFalse(held, "an old 429 made the new one a second attempt: %s"
                         % (held,))
        self.assertTrue([one for one in report.dispatch["woken"]
                         if one.get("reason") == "provider_error"],
                        report.dispatch)

    def test_a_hold_ends_when_a_later_turn_ends_well(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self._fail(governor, sid, 401)
        report = self.tick(governor)
        self.assertTrue([one for one in report.dispatch["no_start"]
                         if one.get("state") == "held"], report.dispatch)
        # the owner talks to the session itself and that turn ends well
        one = governor.host.fake.sessions[sid]
        governor.host.fake._prompt(one, "owner-says-go",
                                   {"content": [{"type": "text", "text": "go"}]})
        governor.host.fake.finish(sid, "completed")
        report = self.tick(governor)
        self.assertFalse([row for row in report.dispatch["no_start"]
                          if row.get("state") == "held"],
                         "the hold outlived a later well-ended turn: %s"
                         % (report.dispatch,))
        self.assertFalse(reasons.held(self.conn, LANE),
                         "the hold row was not released: %r"
                         % (reasons.held(self.conn, LANE),))
        self.assertTrue([one for one in report.dispatch["woken"]],
                        "a released lane was not woken")

    def test_an_owner_directive_ends_a_hold(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self._fail(governor, sid, 401)
        self.tick(governor)
        stamp = governor.now()
        self.conn.execute(
            "INSERT INTO rulings(id, kind, text, text_hash, source_id, "
            "author_kind, verbatim, created_at) VALUES('r-1', 'directive', "
            "'go', ?, 'src-1', 'owner', 1, ?)",
            (hashlib.sha256(b"go").hexdigest(), stamp))
        # AUT-3: "Directives become register rows, written back to the ticket
        # before dispatch" (plan line 163; 5.1 #33 "dispatch refused until
        # ruling written back"), and "a wake is a start" (GOV-6 R21, line 141)
        # -- so the owner's directive carries its write-back here, as the row a
        # governor that may wake the lane would have
        self.conn.execute(
            "INSERT INTO directives(id, ruling_id, ticket_key, text, "
            "created_at, written_back_at, written_back_comment_id) "
            "VALUES('d-1', 'r-1', ?, 'go', ?, ?, 'jira:comment:1')",
            (TICKET, stamp, stamp))
        self.conn.commit()
        report = self.tick(governor)
        self.assertFalse([row for row in report.dispatch["no_start"]
                          if row.get("state") == "held"],
                         "the hold outlived the owner's new directive")
        self.assertFalse(reasons.held(self.conn, LANE),
                         "the hold row was not released: %r"
                         % (reasons.held(self.conn, LANE),))
        self.assertTrue([one for one in report.dispatch["woken"]
                         if one.get("reason") == "new_input"], report.dispatch)

    def test_the_hold_is_named_in_the_tick_record(self):
        governor = self.governor(retry={"wait_base_s": 0})
        self.tick(governor)
        sid = next(iter(governor.host.fake.sessions))
        self._fail(governor, sid, 401)
        report = self.tick(governor)
        record = json.loads(gov_kit.events(self.conn, "tick")[-1]["payload"])
        self.assertTrue(record.get("held"), record)
        self.assertIn("401", json.dumps(record.get("held")))


class K1BarEpisode(GovCase):
    """K1 also covers S5's hook: its pages go through the governor's path."""

    def _hook(self, host, page, keys, governor):
        import bar_hook
        return bar_hook.Hook(
            host=host, account="gov-bot", refs=["integration/s2"],
            expected={"integration/s2": {"required_approvals": "present"}},
            page=page, posted=lambda key: key in keys,
            conn=self.conn, ledger=governor.store(),
            state_path=str(Path(self.roots.state) / "bar-drift.json"))

    def test_a_settings_drift_cured_and_returned_pages_again(self):
        from test_gov_bar_real import FakeHost
        host = FakeHost(prs=[], settings={"integration/s2": [
            ifc.SettingView("required_approvals", "not_wanted", "not set")]})
        paged, keys = [], set()

        def page(reason, key):
            paged.append((reason.code, key))
            keys.add(key)
            return "sent"

        governor = self.governor()
        hook = self._hook(host, page, keys, governor)
        hook.tick(now=1000.0, webhook="forced")
        self.assertTrue(paged, "the drift sent no page")
        host.settings["integration/s2"] = [ifc.SettingView(
            "required_approvals", "present", "1")]
        hook.tick(now=1100.0, webhook="forced")     # cured
        host.settings["integration/s2"] = [ifc.SettingView(
            "required_approvals", "not_wanted", "not set")]
        hook.tick(now=1200.0, webhook="forced")     # back
        self.assertEqual(len(paged), 2,
                         "a returned drift sent no second page: %s" % (paged,))
        self.assertNotEqual(paged[0][1], paged[1][1],
                            "the second episode kept the first key")

    def test_a_failed_revoke_cured_and_returned_pages_again(self):
        from test_gov_bar_real import FakeHost
        host = FakeHost(prs=[])
        paged, keys = [], set()

        def page(reason, key):
            paged.append((reason.code, key))
            keys.add(key)
            return "sent"

        governor = self.governor()
        hook = self._hook(host, page, keys, governor)
        import refusal
        reason = refusal.make("revoke_failed", "7", "the host did not show it gone")
        hook._page(reason, "revoke_failed:7:head")
        hook._clear("revoke_failed", "7")
        hook._page(reason, "revoke_failed:7:head")
        self.assertEqual(len(paged), 2,
                         "a returned revoke failure sent no second page: %s"
                         % (paged,))
        self.assertNotEqual(paged[0][1], paged[1][1])


class K3Unreadable(GovCase):
    """K3: an unreadable slot is busy, and named."""

    def test_an_unreadable_slot_is_busy_and_named(self):
        governor = self.governor()
        self.tick(governor)

        class Host:
            def session(self, session_id):
                raise RuntimeError("the host cannot be read")

        row = tick.reading_now(self.roots.state, governor.leases(), Host())
        self.assertGreaterEqual(row["provider_in_flight"], 1, row)
        self.assertIn("unreadable", row["provider_source"])


class K4CapAfterStart(GovCase):
    """K4: a start whose turn the host does not show yet is busy."""

    def test_the_cap_is_not_passed_in_the_tick_after_a_start(self):
        targets = [_target("t-%d" % n, "s7b/c%d" % n)
                   for n in (1, 2, 3)]
        targets.append(_target("t-4", "s7b/c4", "PROJ-2"))
        governor = self.governor(
            targets=targets,
            cap=dict(gov_kit.CAP, provider_max_in_flight=3))
        first = self.tick(governor)
        self.assertEqual(len(first.dispatch["started"]), 3, first.dispatch)
        # the host answers idle for them and shows no ended turn yet
        for one in governor.host.fake.sessions.values():
            one["activity"] = "idle"
            one["turn"] = None
            one["active"] = None
            one.pop("turns", None)
            one["turns"] = []
        row = tick.reading_now(self.roots.state, governor.leases(), governor.host)
        self.assertEqual(row["provider_in_flight"], 3,
                         "a just-started session whose turn is not shown was "
                         "not counted: %s" % (row,))
        report = self.tick(governor)
        self.assertEqual(len(report.dispatch["started"]), 0,
                         "the cap was passed in the tick after a start: %s"
                         % (report.dispatch,))


class K5Throttle(GovCase):
    """K5: the tracker is read only when a beat is due."""

    def test_a_beat_not_due_reads_no_comment(self):
        class Adapter:
            reads = 0

            def read_comments(self, ticket):
                self.reads += 1
                return []

            def comment(self, *args, **kwargs):
                raise AssertionError("a beat not due wrote a comment")

        adapter = Adapter()
        answer = deadman.write_tracker_heartbeat(
            adapter, "PROJ-2", epoch=1000.0, last_epoch=900.0)
        self.assertEqual(answer["state"], "not_due")
        self.assertEqual(adapter.reads, 0,
                         "the beat read the whole issue to learn it was fresh")


class M1Ceiling(GovCase):
    """M1: a governor always has a ceiling, and the record names the default."""

    def test_a_governor_without_the_key_has_the_default_ceiling(self):
        import wal
        governor = self.governor()
        report = self.tick(governor)
        self.assertIn(report.wal.get("state"),
                      (wal.UNDER, wal.HELD, wal.OVER), report.wal)
        self.assertEqual(report.wal.get("ceiling"),
                         wal.DEFAULT_CEILING_BYTES)
        self.assertEqual(report.wal.get("ceiling_source"), "default")
        record = json.loads(gov_kit.events(self.conn, "tick")[-1]["payload"])
        self.assertEqual(record["wal"]["ceiling"], wal.DEFAULT_CEILING_BYTES)
        self.assertEqual(record["wal"]["ceiling_source"], "default")

    def test_the_config_s_ceiling_is_named_as_its_own(self):
        import wal
        governor = self.governor(wal_ceiling_bytes=64 * 1024 ** 2)
        report = self.tick(governor)
        self.assertEqual(report.wal.get("ceiling"), 64 * 1024 ** 2)
        self.assertEqual(report.wal.get("ceiling_source"), "config")
        self.assertNotEqual(report.wal.get("ceiling"),
                            wal.DEFAULT_CEILING_BYTES)


class M2Page(GovCase):
    """M2: a refused backup or an unreadable log pages, once per condition."""

    def _at(self, minutes):
        from datetime import datetime, timedelta, timezone
        moment = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc) + \
            timedelta(minutes=minutes)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_a_refused_backup_pages_when_none_was_taken_for_two_intervals(self):
        blocker = self.roots.tmp / "not-a-folder"
        blocker.write_text("a file, not a folder", encoding="utf-8")
        governor = self.governor(backups=str(blocker / "backups"),
                                 backup_interval_seconds=3600)
        governor._clock.set(self._at(0))
        first = governor.run_tick()
        self.assertEqual(first.backup["state"], "refused", first.backup)
        self.assertFalse(first.backup.get("page"), first.backup)
        governor._clock.set(self._at(121))
        second = governor.run_tick()
        self.assertTrue(second.backup.get("page"), second.backup)
        self.assertEqual(second.backup["page"]["code"], "backup_stale")
        governor._clock.set(self._at(122))
        third = governor.run_tick()
        pages = [one for one in governor._raw_tracker.comments.get(TICKET, ())
                 if "backup_stale" in str(one.key or "")]
        self.assertEqual(len(pages), 1,
                         "the refused backup paged %d times" % len(pages))
        self.assertEqual(third.backup["page"]["comment_id"],
                         second.backup["page"]["comment_id"], third.backup)

    def test_the_condition_closes_with_the_next_backup_taken(self):
        good = self.roots.tmp / "backups"
        good.mkdir(parents=True, exist_ok=True)
        blocker = self.roots.tmp / "not-a-folder"
        blocker.write_text("a file, not a folder", encoding="utf-8")
        bad = self.governor(backups=str(blocker / "backups"),
                            backup_interval_seconds=3600)
        bad._clock.set(self._at(0))
        bad.run_tick()
        bad._clock.set(self._at(121))
        bad.run_tick()
        self.assertTrue([one for one in
                         bad._raw_tracker.comments.get(TICKET, ())
                         if "backup_stale" in str(one.key or "")])
        bad.close()
        good_governor = self.governor(backups=str(good),
                                      backup_interval_seconds=3600)
        good_governor._clock.set(self._at(122))
        taken = good_governor.run_tick()
        self.assertEqual(taken.backup["state"], "taken", taken.backup)
        closed = [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='page_condition' AND "
            "json_extract(payload, '$.state')='closed'")]
        self.assertTrue(closed, "the backup condition did not close")

    def test_a_refused_wal_answer_pages_once(self):
        import wal
        governor = self.governor()
        real = wal.check

        def refuse(*args, **kwargs):
            raise RuntimeError("the checkpoint cannot be taken")

        wal.check = refuse
        try:
            first = self.tick(governor)
            second = self.tick(governor)
        finally:
            wal.check = real
        self.assertEqual(first.wal["state"], "refused", first.wal)
        self.assertTrue(first.wal.get("page"), first.wal)
        self.assertEqual(second.wal["page"]["comment_id"],
                         first.wal["page"]["comment_id"], second.wal)
        pages = [one for one in governor._raw_tracker.comments.get(TICKET, ())
                 if "wal_unreadable" in str(one.key or "")]
        self.assertEqual(len(pages), 1)


class M3Reader(GovCase):
    """M3: the bound interrupts the statement, and a void read is no status."""

    def test_a_statement_past_its_bound_is_interrupted(self):
        import wal
        governor = self.governor()
        self.tick(governor)
        slow = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c "
                "WHERE x < 20000000) SELECT count(*) FROM c")
        started = time.perf_counter()
        with self.assertRaises(wal.ReadingVoid):
            with wal.reader(self.conn, "slow", 0.25) as read:
                read(lambda one: one.execute(slow).fetchone())
        spent = time.perf_counter() - started
        self.assertLess(spent, 1.5,
                        "the statement ran past its bound (%.2fs); the bound "
                        "does not interrupt it" % spent)

    def test_a_void_reading_is_an_unreadable_status_not_half(self):
        import views
        import wal
        governor = self.governor()
        self.tick(governor)
        real = wal.reader

        def void(*args, **kwargs):
            raise wal.ReadingVoid("status", 5)

        wal.reader = void
        try:
            answer = views.status(str(self.roots.state),
                                  db_path=str(self.roots.db))
        finally:
            wal.reader = real
        self.assertTrue(answer["rows"], answer)
        self.assertTrue(all(one["state"] == views.UNREADABLE
                            for one in answer["rows"]),
                        "a void reading left %d readable row(s): %s"
                        % (len([one for one in answer["rows"]
                                if one["state"] != views.UNREADABLE]),
                           answer["rows"][:2]))


class M4HolderLine(unittest.TestCase):
    """M4: the line says how long the reader has been open, not its bound."""

    def test_the_line_prints_the_time_open(self):
        import tick as tick_module
        line = tick_module._holder_line([
            {"pid": 4242, "what": "status", "opened_at": time.time() - 3.0,
             "bound_seconds": 5}])
        self.assertIn("open 3", line)
        self.assertNotIn("open 5", line)


class JoinCase(GovCase):
    """The targets and the moved clock the N cases share."""

    def _target(self, n):
        ticket = "PROJ-%d" % n
        body = dict(gov_kit.TARGET)
        body.update(key="t-%d" % n, lane="s7b/n%d" % n,
                    tracker_ticket=ticket, repo="example/n%d" % n,
                    selection={"keys": [ticket]})
        return body


    def _seed(self, governor, count):
        for index in range(1, count + 1):
            key = "PROJ-%d" % index
            governor._raw_tracker.tickets[key] = ifc.TicketView(
                key, "In Progress", 0, title=key, body="the acceptance text")
        # WIRE-A: a queued ticket is dispatched only on a published plan; the
        # kit's own seeding is what records it (PLN-3), as the plan step would
        self.seed_plans(governor, self.roots.config(
            targets=[{"tracker_ticket": "PROJ-%d" % index}
                     for index in range(1, count + 1)]))

    @staticmethod
    def _plus(stamp, seconds):
        from datetime import datetime, timedelta
        moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ") + \
            timedelta(seconds=seconds)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class N1Settle(JoinCase):
    """N1: the meter's 300 s window, and the provider counted once."""

    def test_a_room_for_two_is_not_refilled_by_young_starts(self):
        ram = gov_kit.ROOM["ram_bytes"]        # the kit's room, not this machine's
        peak = max(1, int(ram * 0.4))          # floor(ram / peak) is 2
        governor = self.governor(
            cap=dict(gov_kit.CAP, lane_peak_bytes=peak,
                     provider_max_in_flight=100),
            targets=[self._target(n) for n in (1, 2, 3)])
        self._seed(governor, 3)
        base = governor.now()
        governor._clock.set(base)
        first = governor.run_tick()
        self.assertEqual(len(first.dispatch["started"]), 2, first.dispatch)
        for seconds in (30, 270):
            governor._clock.set(self._plus(base, seconds))
            later = governor.run_tick()
            self.assertEqual(later.dispatch["started"], [],
                             "a room for two was refilled by young starts at "
                             "%ss: %s" % (seconds, later.dispatch))
        governor._clock.set(self._plus(base, 301))
        after = governor.run_tick()
        self.assertTrue(after.dispatch["started"],
                        "the window's end did not free the room: %s"
                        % (after.dispatch,))

    def test_two_young_lanes_leave_exactly_one_provider_place(self):
        targets = [self._target(n) for n in (1, 2, 3)]
        governor = self.governor(
            cap=dict(gov_kit.CAP, provider_max_in_flight=3),
            targets=targets[:2])
        self._seed(governor, 3)
        base = governor.now()
        governor._clock.set(base)
        started = governor.run_tick()
        self.assertEqual(len(started.dispatch["started"]), 2, started.dispatch)
        governor.targets = tuple(targets)      # the third ticket is waiting now
        governor._clock.set(self._plus(base, 30))
        out = governor.run_tick()
        self.assertEqual(len(out.dispatch["started"]), 1,
                         "two young lanes of three left %d place(s): %s"
                         % (len(out.dispatch["started"]), out.dispatch))

    def test_a_released_young_slot_gives_its_place_back(self):
        governor = self.governor(
            cap=dict(gov_kit.CAP, provider_max_in_flight=3),
            targets=[self._target(n) for n in (1, 2, 3, 4)])
        self._seed(governor, 4)
        base = governor.now()
        governor._clock.set(base)
        first = governor.run_tick()
        self.assertEqual(len(first.dispatch["started"]), 3, first.dispatch)
        slot = governor.leases().held_slots()[0]
        governor.leases().release_slot(slot.slot_id, slot.session_id)
        governor._clock.set(self._plus(base, 30))
        out = governor.run_tick()
        self.assertEqual(len(out.dispatch["started"]), 1,
                         "the released place was not taken: %s"
                         % (out.dispatch,))

    def test_old_lanes_still_count(self):
        targets = [self._target(n) for n in (1, 2, 3)]
        governor = self.governor(
            cap=dict(gov_kit.CAP, provider_max_in_flight=2),
            targets=targets[:2])
        self._seed(governor, 3)
        base = governor.now()
        governor._clock.set(base)
        started = governor.run_tick()
        self.assertEqual(len(started.dispatch["started"]), 2, started.dispatch)
        governor.targets = tuple(targets)
        governor._clock.set(self._plus(base, 301))
        out = governor.run_tick()
        self.assertEqual(out.dispatch["started"], [],
                         "two old busy lanes left room: %s" % (out.dispatch,))


class N2Raised(GovCase):
    """N2: a backup fault that raises goes through the same overdue page."""

    def _at(self, minutes):
        from datetime import datetime, timedelta, timezone
        moment = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc) + \
            timedelta(minutes=minutes)
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_a_raised_backup_fault_pages_when_the_last_good_one_is_old(self):
        import backups
        real = backups.hour

        def boom(*args, **kwargs):
            raise RuntimeError("the store cannot be copied")

        backups.hour = boom
        try:
            governor = self.governor(backup_interval_seconds=3600)
            governor._clock.set(self._at(0))
            first = governor.run_tick()
            self.assertEqual(first.backup["state"], "refused", first.backup)
            self.assertFalse(first.backup.get("page"), first.backup)
            governor._clock.set(self._at(121))
            second = governor.run_tick()
        finally:
            backups.hour = real
        self.assertTrue(second.backup.get("page"),
                        "a raised backup fault did not page: %s"
                        % (second.backup,))
        self.assertEqual(second.backup["page"]["code"], "backup_stale")


class N3Orphan(JoinCase):
    """N3: the benefit of the doubt ends with the meter's window."""

    def _orphan(self, governor, lane):
        """The state a kill between create and prompt leaves: a session, a
        slot, a session lease, and a ticket that went quiet."""
        sid = "session_orphan"
        governor.host.fake.add(sid, ">> " + lane, metadata={"bvh_lane": lane})
        lease = governor.leases().acquire(
            "session", lane + "/orphan", "governor/" + lane,
            (ifc.ProcessIdentity.current(),), 3600)
        governor.leases().acquire_slot(lane, sid, None, 3600, lease.lease_id)
        self.conn.execute(
            "INSERT INTO sessions(sid, name, state, lane, lease_id) "
            "VALUES(?, ?, 'active', ?, ?)",
            (sid, ">> " + lane, lane, lease.lease_id))
        self.conn.commit()
        return sid

    def test_an_orphan_slot_lasts_the_window_and_is_then_released(self):
        targets = [self._target(1), self._target(2)]
        governor = self.governor(
            cap=dict(gov_kit.CAP, provider_max_in_flight=1),
            targets=targets)
        self._seed(governor, 2)
        # the orphan's ticket is quiet, so no wake keeps its slot
        governor._raw_tracker.tickets["PROJ-1"] = ifc.TicketView(
            "PROJ-1", "DONE", 1)
        base = governor.now()
        governor._clock.set(base)
        orphan = self._orphan(governor, "s7b/n1")
        governor._clock.set(self._plus(base, 30))
        young = governor.run_tick()
        kept = [one for one in young.dispatch["idle"]["kept"]
                if one.get("session_id") == orphan]
        self.assertTrue(kept, "the young orphan's slot was released: %s"
                        % (young.dispatch["idle"],))
        self.assertIn("turn", str(kept[0].get("why")),
                      "the young orphan was kept for another reason: %s" % (kept,))
        self.assertEqual(young.dispatch["started"], [],
                         "the waiting lane started past the orphan's place: %s"
                         % (young.dispatch,))
        governor._clock.set(self._plus(base, 301))
        old = governor.run_tick()
        released = [one for one in old.dispatch["idle"]["released"]
                    if one.get("session_id") == orphan]
        by_decision = [one for one in old.dispatch["no_start"]
                       if one.get("lane") == "s7b/n1"
                       and one.get("slot_released")]
        self.assertTrue(released or by_decision,
                        "the orphan's slot outlived the window: %s"
                        % (old.dispatch["idle"],))
        self.assertTrue([one for one in old.dispatch["started"]
                         if one.get("lane") == "s7b/n2"],
                        "the next waiting lane did not start: %s"
                        % (old.dispatch,))

    def test_an_orphan_of_a_lane_the_tick_never_decides_ends_with_the_window(self):
        # a lane whose target is refused never reaches the decision stage, so
        # only the release stage can free its slot: without the window there,
        # the doubt would hold it for ever
        targets = [self._target(2)]
        governor = self.governor(
            cap=dict(gov_kit.CAP, provider_max_in_flight=1),
            targets=targets)
        self._seed(governor, 2)
        base = governor.now()
        governor._clock.set(base)
        orphan = self._orphan(governor, "s7b/n1")
        governor._clock.set(self._plus(base, 30))
        young = governor.run_tick()
        self.assertTrue([one for one in young.dispatch["idle"]["kept"]
                         if one.get("session_id") == orphan],
                        "the young orphan's slot was released: %s"
                        % (young.dispatch["idle"],))
        governor._clock.set(self._plus(base, 301))
        old = governor.run_tick()
        self.assertTrue([one for one in old.dispatch["idle"]["released"]
                         if one.get("session_id") == orphan],
                        "the orphan's slot outlived the window: %s"
                        % (old.dispatch["idle"],))


class J4ConfigReaders(unittest.TestCase):
    """J4: the optional keys and the code's readers are one list."""

    def _names(self, path, loose=False):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found = set()

        def is_config(node):
            return ((isinstance(node, ast.Name) and node.id == "config")
                    or (isinstance(node, ast.Attribute)
                        and node.attr == "config"))

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            if isinstance(function, ast.Attribute) and function.attr == "get" \
                    and (loose or is_config(function.value)) and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value,
                                                                 str):
                    found.add(first.value)
            if isinstance(function, ast.Name) and function.id == "_path" \
                    and len(node.args) >= 2 \
                    and isinstance(node.args[0], ast.Name) \
                    and node.args[0].id == "config" \
                    and isinstance(node.args[1], ast.Constant) \
                    and isinstance(node.args[1].value, str):
                found.add(node.args[1].value)
            if isinstance(node, ast.Subscript) and is_config(node.value) \
                    and isinstance(node.slice, ast.Constant) \
                    and isinstance(node.slice.value, str):
                found.add(node.slice.value)
        return found

    def test_every_optional_key_has_a_reader_and_every_reader_a_key(self):
        known = set(tick.CONFIG_REQUIRED) | set(tick.CONFIG_OPTIONAL)
        readers = set()
        # WIRE-B's planner reads its own key (`planner`); the list names it so
        # an optional key and its reader stay one list
        for name in ("tick.py", "adapters.py", "dispatch.py", "planner.py",
                     "upkeep.py"):
            readers |= self._names(_GOV / name)
        for name in ("backups.py", "wal.py"):
            readers |= self._names(_GOV / name, loose=True)
        self.assertFalse(readers - known,
                         "the code reads config keys the list does not name: %s"
                         % sorted(readers - known))
        self.assertFalse(set(tick.CONFIG_OPTIONAL) - readers,
                         "optional keys no shipped code reads: %s"
                         % sorted(set(tick.CONFIG_OPTIONAL) - readers))


if __name__ == "__main__":
    unittest.main()
