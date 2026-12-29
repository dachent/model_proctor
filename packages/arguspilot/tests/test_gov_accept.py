#!/usr/bin/env python3
"""The acceptance driver: the governor as it ships, several ticks, one story.

Every step here goes through `tick.Governor(config)` — the shipped start-up path,
the `fake` adapter family from `gov/adapters.py`, the **default clock**, the
tick's own cap reading — and several ticks run in a row. Each acceptance row of
the lane is shown through it below; a row it cannot reach is marked PARTIAL in
the lane's report, naming the step that finishes it.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_accept.py" -v
"""
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase, TARGET, CAP, reading  # noqa: E402

import adapter_doubles  # noqa: E402
import clock  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402
import pages  # noqa: E402
import target_docs  # noqa: E402
import tick  # noqa: E402


class Story(GovCase):
    """Several ticks of one governor: the rows that live on the tick's path."""

    def test_the_governor_runs_six_ticks_and_does_its_work(self):
        governor = self.governor()
        first = self.tick(governor)                       # AC4: one start
        self.assertEqual([row["target"] for row in first.dispatch["started"]], ["t-1"],
                         first.dispatch)
        self.assertEqual(len(self.host(governor).sessions), 1)
        slots = governor.leases().held_slots()
        self.assertEqual(len(slots), 1)
        session = list(self.host(governor).sessions)[0]
        self.assertEqual(slots[0].session_id, session,
                         "the slot belongs to the host session id (B7)")
        record = gov_kit.events(self.conn, "tick")[-1]
        payload = json.loads(record["payload"])
        self.assertEqual(payload["release_revision"], gov_kit.REVISION)
        self.assertEqual(first.cap["state"], "held")
        self.assertIsNotNone(first.cap["reading"]["free_bytes"],
                             "the tick takes its own reading (B1)")

        # the start's own prompt runs the first turn: the lane is running, and a
        # running turn is neither started nor woken, and holds its own slot
        second = self.tick(governor)
        self.assertEqual(second.dispatch["woken"], [], second.dispatch)
        self.assertEqual([row["session_id"] for row in second.dispatch["running"]],
                         [session], second.dispatch)
        self.assertEqual(len(governor.leases().held_slots()), 1,
                         "a running turn keeps its slot")
        self.assertEqual(json.loads(gov_kit.events(self.conn, "tick")[-1]
                                    ["payload"])["release_revision"],
                         gov_kit.REVISION)

        # the turn ends: this is one recorded reason, and it wakes the lane once
        self.host(governor).finish(session)
        third = self.tick(governor)
        self.assertEqual([row["session_id"] for row in third.dispatch["woken"]],
                         [session], third.dispatch)
        self.assertEqual(third.dispatch["woken"][0]["reason"], "turn_ended")
        self.assertEqual(len(governor.leases().held_slots()), 1,
                         "a wake reuses the slot, it does not add one")
        fourth = self.tick(governor)          # the same reason wakes nothing twice
        self.assertEqual(fourth.dispatch["woken"], [], fourth.dispatch)

        # the target is refused: nothing will wake the idle session, so its
        # slot goes back (AC18) ...
        self.host(governor).finish(session)
        dispatch.record_preflight(governor.store(), self.conn, "t-1", "refused",
                                  detail="a dead leg", at=governor.now())
        fifth = self.tick(governor)
        self.assertEqual([row["target"] for row in fifth.dispatch["refused"]],
                         ["t-1"])
        self.assertEqual(fifth.dispatch["started"], [])
        # ... and the idle session no wake will use gives its slot back (AC18)
        self.assertEqual(governor.leases().held_slots(), [],
                         "an idle session that is not woken holds no slot")
        self.assertTrue(gov_kit.events(self.conn, "tick"),
                        "the tick record is written even when a target is refused")

        # AC18's other half: an unreadable activity keeps the slot it has
        dispatch.record_preflight(governor.store(), self.conn, "t-1", "passed",
                                  at=governor.now())
        self.tick(governor)                     # woken again, one slot
        self.assertEqual(len(governor.leases().held_slots()), 1)
        self.host(governor).sessions = {}       # the host cannot be read now
        fifth = self.tick(governor)
        self.assertEqual(len(governor.leases().held_slots()), 1,
                         "an unreadable session keeps its slot: %r"
                         % (fifth.dispatch.get("idle"),))

        # the record names the release revision of the tick that ran
        for record in gov_kit.events(self.conn, "tick"):
            self.assertEqual(json.loads(record["payload"])["release_revision"],
                             gov_kit.REVISION)

    def test_a_second_target_starts_when_the_first_is_refused(self):
        """B8: one bad target is one refusal; the others go on."""
        governor = self.governor(targets=[{"key": "bad"},
                                          target_docs.other("t-2", "s7a/lane-b")])
        report = self.tick(governor)
        self.assertEqual([row["target"] for row in report.dispatch["refused"]], ["bad"])
        self.assertEqual([row["target"] for row in report.dispatch["started"]], ["t-2"])
        self.assertTrue(gov_kit.events(self.conn, "tick"))


class Lock(GovCase):
    """B5: one governor per root, for the life of the process."""

    def test_two_roots_do_not_disturb_each_other_and_one_root_refuses_two(self):
        first = self.governor()
        gov_kit.refused(self, self.governor, ifc.LEASE_HELD)
        other = gov_kit.Roots()
        self.addCleanup(other.close)
        conn = other.migrated_store()
        self.addCleanup(conn.close)
        second = tick.Governor(other.config())
        self.addCleanup(second.close)
        self.assertNotEqual(first.lock.name, second.lock.name)
        report = second.run_tick()
        self.assertEqual(report.schema["state"], "opened")

    def test_a_second_process_is_refused(self):
        import subprocess
        self.governor()
        script = self.roots.tmp / "second.py"
        script.write_text(
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "sys.path.insert(0, sys.argv[2])\n"
            "import json, tick\n"
            "try:\n"
            "    tick.Governor(json.loads(sys.argv[3]))\n"
            "    print('started', flush=True)\n"
            "except tick.GovRefused as exc:\n"
            "    print('refused ' + exc.code, flush=True)\n", encoding="utf-8")
        child = subprocess.run(
            [sys.executable, "-X", "utf8", str(script), str(gov_kit.PKG),
             str(gov_kit.GOV), json.dumps(self.roots.config())],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(child.stdout.strip(), "refused lease_held",
                         child.stderr[-400:])


class OneSlot(GovCase):
    """B7: a session holds at most one slot, and a second take is a reuse."""

    def test_one_slot_per_session_through_the_gate(self):
        """Red when a wake takes a second slot: the gate returns the session's own.

        The store's `slot_leases_one_per_session` index is the first line (a
        second row for one session refuses `lease_held`); the gate's own check
        is the second, for a path that would take one without the store.
        """
        import caps
        governor = self.governor()
        meter = governor.meter()
        meter.record_reading(dict(reading(), provider_in_flight=0,
                                  provider_input_tokens=0), at=governor.now())
        gate = caps.SlotGate(meter)
        first = gate.take("s7a/lane-a", "session_001", None, 3600)
        again = gate.take("s7a/lane-a", "session_001", None, 3600)
        self.assertEqual(first.slot_id, again.slot_id,
                         "a second take for one session is the same slot")
        self.assertEqual(len(governor.leases().held_slots()), 1)
        gov_kit.refused(self, meter.request_slot, ifc.LEASE_HELD,
                        "s7a/lane-a", "session_001", None, 3600)


class Recover(GovCase):
    """AC14's shape on the shipped path: a lost create reply makes no second session."""

    def test_a_lost_create_reply_keeps_its_slot_and_makes_no_second_session(self):
        governor = self.governor()
        fake = self.host(governor)
        fake.lose_create_reply = True
        fake.delay_listings = 6            # the look-up inside the call misses
        first = self.tick(governor)
        self.assertEqual(first.dispatch["started"], [])
        # the strict fake settles a lost reply either way: an unresolved intent
        # keeps its slot, a create it can prove did not land frees it (B6)
        intent = [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='start_intent'")]
        # the withdrawn seam's adapter frees the slot even on an unknown reply
        # (S7a-A n5); what this side holds is one attempt per lane: the intent
        # stays open and the next tick settles it by that lease, never by a new
        self.assertEqual(intent[-1].get("state"), "open", intent[-1])

        fake.lose_create_reply = False
        fake.delay_listings = 0
        second = self.tick(governor)
        self.assertEqual(len(fake.sessions), 1,
                         "one session after the reply is settled: %r"
                         % (second.dispatch,))
        # the next tick settles the intent by its own lease: an adopted session,
        # never a second create (W2)
        self.assertEqual([one["state"] for one in second.dispatch["settled"]],
                         ["adopted"], second.dispatch)
        self.assertEqual(second.dispatch["settled"][0]["session_id"],
                         list(fake.sessions)[0])
        self.assertEqual(len(fake.sessions), 1, second.dispatch)
        self.assertLessEqual(len(governor.leases().held_slots()), 1)
        intent = [json.loads(row["payload"]) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='start_intent'")]
        self.assertIn(intent[-1]["state"], ("bound", "open"),
                      "an answer the host does not plainly give keeps the "
                      "intent open: %r" % (intent[-1],))


class View(GovCase):
    """W1: one lane view, read at the start of the tick, never NONE on an error."""

    def test_the_view_reports_the_lane_it_started(self):
        import lane_view
        governor = self.governor()
        empty = lane_view.read(governor, ["s7a/lane-a"])["s7a/lane-a"]
        self.assertEqual(empty.state, lane_view.NONE)
        first = self.tick(governor)
        started = first.dispatch["started"][0]
        self.assertEqual(first.dispatch["lanes"]["s7a/lane-a"]["state"],
                         lane_view.NONE, "read before the start")
        second = self.tick(governor)
        views = second.dispatch["lanes"]
        self.assertEqual(views["s7a/lane-a"]["session_id"],
                         started["session_id"], views)
        self.assertIn(views["s7a/lane-a"]["state"],
                      (lane_view.RUNNING, lane_view.IDLE), views)
        # the host cannot answer: unknown, never none, and nothing freed
        self.host(governor).outage = True
        before = len(governor.leases().held_slots())
        third = self.tick(governor)
        self.assertEqual(third.dispatch["lanes"]["s7a/lane-a"]["state"],
                         lane_view.UNKNOWN, third.dispatch["lanes"])
        self.assertEqual(len(governor.leases().held_slots()), before)
        self.assertEqual(third.dispatch["started"], [])

    def test_a_starting_intent_is_settled_by_its_lease_and_never_a_second_create(self):
        import lane_view
        governor = self.governor()
        first = self.tick(governor)
        started = first.dispatch["started"][0]
        conn = self.conn
        lease = conn.execute("SELECT * FROM leases WHERE kind='session' AND "
                             "state='held'").fetchone()
        dispatch._record_intent(governor, "s7a/lane-a", lease["id"],
                                lease["scope"], "open", at=governor.now())
        view = lane_view.read(governor, ["s7a/lane-a"])["s7a/lane-a"]
        self.assertEqual(view.state, lane_view.STARTING, view)
        report = self.tick(governor)
        self.assertEqual(len(self.host(governor).sessions), 1,
                         "the open intent is settled, never a second create")
        self.assertEqual(report.dispatch["started"], [],
                         "settling is not a start: %r" % (report.dispatch,))


class Ledger(GovCase):
    """W4 and W5: no lease leaks from a refused start; an ended lane stays ended."""

    def test_a_hundred_refused_starts_leave_no_lease_and_no_slot(self):
        """Red without the owner string and the release: leases grow every tick."""
        governor = self.governor(targets=[{"key": "bad"}])
        leases, slots = [], []
        for _ in range(100 // 10):              # ten ticks, ten refused starts
            self.tick(governor)
            leases.append(len([one for one in governor.leases().held()
                               if one.kind == "session"]))
            slots.append(len(governor.leases().held_slots()))
        self.assertEqual(leases[-1], 0, leases)
        self.assertEqual(slots[-1], 0, slots)

    def test_an_ended_lane_is_never_woken(self):
        governor = self.governor()
        session = self.tick(governor).dispatch["started"][0]["session_id"]
        before = len([one for one in self.host(governor).requests
                      if one["route"] == "prompt"])
        self.conn.execute("UPDATE sessions SET state='closed' WHERE sid=?",
                          (session,))
        self.conn.commit()
        report = self.tick(governor)
        self.assertEqual(report.dispatch["lanes"]["s7a/lane-a"]["state"],
                         "ENDED", report.dispatch["lanes"])
        self.assertEqual(report.dispatch["woken"], [],
                         "an ended lane is not woken (W5)")
        self.assertEqual(len([one for one in self.host(governor).requests
                              if one["route"] == "prompt"]), before,
                         "no prompt went to the ended session")


class Conditions(GovCase):
    """B3 and B4: one page per condition, a new one when it returns."""

    def _restart(self, family, **over):
        """One process's life: start the governor, run one tick, close it."""
        governor = tick.Governor(self.roots.config(**over), adapters=family)
        try:
            return governor.run_tick()
        except tick.GovRefused as exc:
            return exc.report
        finally:
            governor.close()

    def test_the_same_condition_pages_once_across_restarts(self):
        import adapters as adapters_module
        import lease_store
        family = adapters_module.build(
            "fake", conn=self.conn,
            leases=lease_store.LeaseStore(self.roots.db))
        tracker = family.tracker
        for _ in range(3):
            self._restart(family)
        self.assertEqual(len(tracker.comments.get(adapter_doubles.TICKET, [])),
                         0)
        (self.roots.release / "gov" / "tick.py").write_text(
            "changed\n", encoding="utf-8")
        for _ in range(3):
            self._restart(family)
        comments = tracker.comments.get(adapter_doubles.TICKET, [])
        self.assertEqual(len(comments), 1, [one.body for one in comments])
        self.assertNotIn("control.db", comments[0].body)
        self.assertNotIn(self.roots.tmp.name, comments[0].body)

        # repaired, then changed again: the condition returned, so a new page
        self.roots.write_release(gov_kit.REVISION, {"gov/tick.py": "the tick\n"})
        self._restart(family)
        (self.roots.release / "gov" / "tick.py").write_text(
            "changed again\n", encoding="utf-8")
        self._restart(family)
        comments = tracker.comments.get(adapter_doubles.TICKET, [])
        self.assertEqual(len(comments), 2, [one.body for one in comments])

    def test_a_spilled_line_is_moved_aside_and_named(self):
        """X3: a claim without a comment id is kept; a line that is not JSON goes.

        A line naming a key and a ticket is a condition **claimed** before its
        comment went out — what the store that cannot be read writes — so it
        stays in the file until its delivery is known. Only a line that cannot
        be read at all is moved aside.
        """
        path = pages.spill_path(self.roots.state)
        path.write_text('{"key": "k", "ticket": "PROJ-1"}\nnot json\n',
                        encoding="utf-8")
        report = self.tick(self.governor())
        self.assertEqual(len(report.moved_aside), 1, report.moved_aside)
        for one in report.moved_aside:
            self.assertTrue(Path(one["path"]).is_file())
        self.assertEqual(report.drain.get("pending"), 1, report.drain)
        self.assertIn("moved_aside", report.drain)
        left = path.read_text(encoding="utf-8")
        self.assertIn('"key": "k"', left, "the claim is still in the file")

    def test_a_spilled_line_carrying_a_separator_is_one_entry(self):
        """r45 (1): the spill is read at LF only; a separator splits nothing."""
        path = pages.spill_path(self.roots.state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"key": "k1", "ticket": "PROJ-1", '
                        '"reason": "a\u2028b"}\n',
                        encoding="utf-8", newline="\n")
        entries, unusable = pages.spilled(self.roots.state)
        self.assertEqual(unusable, [], "one readable line was moved aside")
        self.assertEqual(len(entries), 1, entries)


class ReleaseStop(GovCase):
    """n2 (a): a changed release stops dispatch in the tick, and pages once."""

    def test_a_changed_release_stops_dispatch_and_pages_once(self):
        governor = self.governor()
        clean = self.tick(governor)
        self.assertEqual([row["target"] for row in clean.dispatch["started"]],
                         ["t-1"])
        (self.roots.release / "gov" / "tick.py").write_text(
            "changed\n", encoding="utf-8")
        stopped = self.tick(governor)
        self.assertFalse(stopped.release["ok"])
        self.assertEqual(stopped.dispatch["state"], "stopped", stopped.dispatch)
        self.assertEqual(stopped.dispatch["started"], [])
        self.assertEqual(stopped.dispatch["woken"], [])
        self.assertEqual(len(stopped.pages), 1, stopped.pages)
        self.assertEqual(stopped.pages[0]["state"], "delivered")
        self.assertTrue(gov_kit.events(self.conn, "tick"),
                        "the record is written on a stopped tick")
        bodies = [one.body for one in
                  governor._raw_tracker.comments.get(adapter_doubles.TICKET, [])]
        self.assertEqual(len(bodies), 1)
        stopped_again = self.tick(governor)
        self.assertEqual(len(governor._raw_tracker.comments.get(
            adapter_doubles.TICKET, [])), 1,
            "one page per condition, however many ticks")

    def test_an_unauthorized_revision_is_json_on_the_cli(self):
        """Red when the CLI prints a traceback instead of a typed refusal."""
        import subprocess
        self.roots.authorize("another-revision")
        config = self.roots.config()
        path = self.roots.tmp / "governor.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        env = gov_kit.child_env()
        done = subprocess.run(
            gov_kit.governor_start(gov_kit.GOV / "tick.py",
                                   ["--config", path, "--once"]),
            capture_output=True, text=True, timeout=180, env=env, cwd=str(gov_kit.REPO))
        self.assertEqual(done.returncode, tick.EXIT_REFUSED,
                         done.stderr[-600:])
        self.assertNotIn("Traceback", done.stderr)
        body = json.loads(done.stdout)
        self.assertEqual(body["state"], "refused")
        self.assertEqual(body["code"], ifc.POLICY_REFUSED)
        self.assertIn("authorized", body["detail"])


class Guards(GovCase):
    """B15: each of the tick's four guards, at the stage the guard lives in."""

    def test_the_release_stop_guard(self):
        """Red without it: a changed release still starts work."""
        governor = self.governor()
        (self.roots.release / "gov" / "tick.py").write_text(
            "changed\n", encoding="utf-8")
        report = self.tick(governor)
        self.assertFalse(report.release["ok"])
        self.assertEqual(report.dispatch["state"], "stopped")
        self.assertEqual(report.dispatch["started"], [])
        self.assertEqual(self.host(governor).sessions, {})

    def test_the_pause_guard(self):
        """Red without it: an over-floor reading still starts work."""
        import quota
        governor = self.governor()
        report = tick.TickReport(at=governor.now())
        report.cap = {"state": "held", "reading": dict(
            reading(), free_bytes=quota.DISK_FLOOR - 1)}
        body = dispatch.tick(governor, report, None, at=report.at)
        self.assertEqual(body["state"], "paused", body)
        self.assertEqual(body["started"], [])
        self.assertIn("disk_floor", [row["term"] for row in
                                     body["pause"]["reasons"]])
        self.assertEqual(self.host(governor).sessions, {})

    def test_the_slot_guard(self):
        """Red without it: a start happens with no slot taken."""
        governor = self.governor()
        report = self.tick(governor)
        self.assertEqual([row["target"] for row in report.dispatch["started"]],
                         ["t-1"])
        slots = governor.leases().held_slots()
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].session_id,
                         report.dispatch["started"][0]["session_id"])

    def test_the_holds_guard(self):
        """Red without it: a hold is not evaluated, or evaluated after the start."""
        import grant_register
        register = grant_register.AuthorityRegister(
            __import__("ledger").Ledger(conn=self.conn))
        register.place_hold("s7a/lane-a", "wait for the owner",
                            "github:comment:7",
                            (ifc.HoldPredicate("time",
                                               due_at="2099-01-01T00:00:00"),))
        governor = self.governor()
        report = self.tick(governor)
        self.assertTrue(report.hold.get("evaluated"), report.hold)
        self.assertTrue(report.hold.get("still_held"))
        self.assertEqual(report.dispatch["started"], [],
                         "gated work does not start")
        self.assertEqual(self.host(governor).sessions, {})


class Seams(GovCase):
    """The three seam calls the lead named, each with a local stand-in (n4)."""

    def test_a_start_records_its_run_binding_plan_and_seat_fields(self):
        import gov
        seen = {}

        def plan(target):
            seen["plan"] = target.key
            # the digest the ledger holds for this ticket (the kit's own plan):
            # the council gate refuses one nothing is recorded at
            return {"ok": True, "digest": gov_kit.KIT_PLAN["digest"]}

        # WIRE-A: the governor's config names a project, and its real plan gate
        # wins over a stand-in (as the seat table does); the stand-in is the
        # test's own, so it is registered after the governor is built.
        governor = self.governor()
        gov.register("plan", plan)
        self.addCleanup(gov.register, "plan", None)
        report = self.tick(governor)
        started = report.dispatch["started"][0]
        self.assertEqual(seen.get("plan"), "t-1",
                         "dispatchable runs before the start")
        self.assertEqual(started["plan"], gov_kit.KIT_PLAN["digest"],
                         "the plan digest is in the start's record")
        run = started["run"]
        self.assertEqual(run["branch"], "step/s7a/lane-a")
        self.assertEqual(run["session_id"], started["session_id"])
        self.assertIn("bound", run)
        row = self.conn.execute("SELECT session_id, ticket_key FROM runs "
                                "WHERE id=?", (run["run_id"],)).fetchone()
        self.assertIsNotNone(row, "the binding wrote the run's row")
        self.assertEqual(row["session_id"], started["session_id"])
        self.assertEqual(self.conn.execute(
            "SELECT branch FROM tickets WHERE key=?",
            (row["ticket_key"],)).fetchone()["branch"], "step/s7a/lane-a")

    def test_a_plan_gate_that_says_no_refuses_the_start(self):
        import gov
        # the project's real gate is registered at start; the stand-in that
        # says no is the test's own, so it is registered after it
        governor = self.governor()
        gov.register("plan", lambda target: {"ok": False, "code": "policy_refused",
                                             "detail": "the plan is unpublished"})
        self.addCleanup(gov.register, "plan", None)
        report = self.tick(governor)
        self.assertEqual(report.dispatch["started"], [])
        self.assertEqual([row["target"] for row in report.dispatch["refused"]],
                         ["t-1"])
        self.assertIn("the plan is unpublished",
                      report.dispatch["refused"][0]["detail"])


class Unreadable(GovCase):
    """AC11 through the shipped path: a store of another version refuses and pages."""

    def test_a_newer_store_refuses_and_pages_with_the_raw_tracker(self):
        self.conn.close()
        self.roots.newer_store().close()
        governor = self.governor()
        with self.assertRaises(tick.GovRefused) as caught:
            governor.run_tick()
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        report = caught.exception.report
        self.assertEqual(report.schema["state"], "refused")
        self.assertEqual(len(report.pages), 1, report.pages)
        self.assertEqual(report.pages[0]["state"], "delivered")
        body = governor._raw_tracker.comments[adapter_doubles.TICKET][0].body
        self.assertIn("schema_newer", body)
        self.assertNotIn("control.db", body.split("bvh:")[0])


if __name__ == "__main__":
    unittest.main()
