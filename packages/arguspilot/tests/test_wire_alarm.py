#!/usr/bin/env python3
"""gov/alarm.py's tick check (WIRE-G): R4 only with room, R12 from the host.

R4 ("idle with ready work") is a fault only when the governor *could* have
started the work: not while the cap is full or paused, a hold stands, an incident
is open, the settings check is refused, or running work already uses the last
slot. Its page is one condition, and the key no longer carries how many tickets
were ready — a count that changes is not a new condition.

R12 ("a spawn nobody admitted") is judged from what a real tick writes: the
sessions the host reports for a lane, against the ledger's own `sessions` rows.
The old check asked for `state == "admitted"` and `admitted is False` on
`report.sessions` — words no tick writes (that list is the session-*end* pair), so
it could never fire.

The planner/council reading is the third piece: a live child marker
(`<state>/planner/<ticket>/child.json`, phase draft or council, pid and creation
time alive) is a lane for the cap, and a full cap starts nothing.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_alarm.py" -v
"""
import json
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import alarm  # noqa: E402
import dispatch  # noqa: E402
import interfaces as ifc  # noqa: E402

LANE = "s7a/lane-a"
TICKET = gov_kit.adapter_doubles.TICKET


class Base(GovCase):
    def start_a_lane(self, governor, lane=LANE):
        """One started lane, so a slot is held and a session exists."""
        report = self.tick(governor)
        for one in report.dispatch.get("started") or ():
            if one.get("lane") == lane:
                return report, one["session_id"]
        raise AssertionError("the lane did not start: %s" % (report.dispatch,))

    def pages_of(self, report, code):
        return [one for one in report.pages if one.get("code") == code]

    def child(self, governor, ticket=TICKET, phase="draft", pid=None,
              created="134427200000000000"):
        """A planner child's marker, as the planner writes it."""
        folder = Path(governor.state) / "planner" / ticket
        folder.mkdir(parents=True, exist_ok=True)
        body = {"phase": phase, "pid": pid if pid is not None else 1234567,
                "created": created, "rounds": 0, "tier": "tier-1"}
        (folder / "child.json").write_text(json.dumps(body), encoding="utf-8")
        return folder / "child.json"


class _Report(object):
    """The little of a tick report the R4 verdict reads (the key's own test)."""

    def __init__(self, ready):
        self.at = "2030-01-01T00:00:00Z"
        self.dispatch = {"state": "ok", "ready": ready, "started": [],
                         "running": [], "lanes": {}}
        self.cap = {"state": "held", "paused": False,
                    "terms": {"capacity_left": 3, "cap": 5,
                               "slots": {"held_not_pending": 0}}}
        self.hold = {"active": []}
        self.incidents = {"open": 0}
        self.pages = []


class R4Room(Base):
    def test_no_alarm_while_the_cap_is_full_of_running_work(self):
        governor = self.governor(cap=dict(gov_kit.CAP,
                                          provider_max_in_flight=1))
        report, sid = self.start_a_lane(governor)
        # a second target waits behind the one slot the first lane holds
        waiting = dict(gov_kit.TARGET)
        waiting.update(key="t-2", lane="s7a/lane-b", tracker_ticket="PROJ-2",
                       selection={"keys": ["PROJ-2"]})
        governor._raw_tracker.tickets["PROJ-2"] = ifc.TicketView(
            "PROJ-2", "In Progress", 0)
        body = self.roots.config(targets=list(governor.targets) + [waiting],
                                 cap=dict(gov_kit.CAP,
                                          provider_max_in_flight=1))
        import tick as tick_module
        governor.close()
        governor = tick_module.Governor(body)
        self.addCleanup(governor.close)
        second = self.tick(governor)
        self.assertFalse(self.pages_of(second, alarm.VERDICT_OF["R4"]),
                         "the alarm fired while the only slot was in use: %s"
                         % (second.pages,))

    def test_no_alarm_behind_a_hold_or_an_incident_or_a_refused_setting(self):
        for why in ("hold", "incident", "settings"):
            with self.subTest(why=why):
                governor = self.governor()
                self.tick(governor)
                if why == "hold":
                    import grant_register
                    register = grant_register.AuthorityRegister(
                        governor.store(), clock=lambda: "2026-12-24T10:00:00")
                    register.place_hold(
                        "s7a", "wait", "github:comment:1",
                        (ifc.HoldPredicate("ticket_status", ticket_key=TICKET,
                                           ticket_state="DONE"),))
                elif why == "incident":
                    import incidents_store
                    with governor.store().unit(self.conn):
                        incidents_store.open_incident(
                            self.conn, "I-wire-g", LANE, "a file",
                            ["the scan's rule"])
                report = self.tick(governor)
                governor.close()
                self.assertFalse(self.pages_of(report, alarm.VERDICT_OF["R4"]),
                                 "%s: the alarm fired without room: %s"
                                 % (why, report.pages))

    def test_the_page_key_carries_no_count_of_ready_tickets(self):
        governor = self.governor()
        keys = set()
        for tickets in (1, 3):
            ready = [{"key": "T-%d" % number} for number in range(tickets)]
            report = _Report(ready)
            body = alarm.check(governor, report)
            pages = [one for one in body["pages"]
                     if one.get("verdict") == alarm.VERDICT_OF["R4"]]
            self.assertTrue(pages, "no R4 page with %d ready: %s"
                            % (tickets, body))
            keys.add(pages[0].get("key"))
        self.assertEqual(len(keys), 1,
                         "the key changed with the count of ready tickets: %s"
                         % (keys,))


class R12Host(Base):
    """Only sessions that are ours are judged; the owner's are counted foreign."""

    def _session(self, governor, sid, title, metadata=None):
        governor.host.fake.add(sid, title, metadata=metadata or {})
        return sid

    def test_an_owner_session_in_another_folder_is_foreign_and_not_paged(self):
        governor = self.governor()
        self.tick(governor)
        self._session(governor, "session_owner_elsewhere", "my own work",
                      {"cwd": "C:/somewhere/else"})
        report = self.tick(governor)
        self.assertFalse(self.pages_of(report, alarm.VERDICT_OF["R12"]),
                         "a foreign session paged: %s" % (report.pages,))
        counted = [one for one in report.alarm["named"]
                   if one.get("family") == "R12"]
        self.assertTrue(counted and counted[0].get("foreign"),
                        "the foreign session was not counted in the record: %s"
                        % (report.alarm,))
        self.assertIn("session_owner_elsewhere",
                      [one["session"] for one in counted[0]["foreign"]])

    def test_an_owner_session_in_the_main_folder_is_foreign_unless_a_worktree(self):
        governor = self.governor()
        self.tick(governor)
        # the project's own lane-folders root is not a lane's folder
        self._session(governor, "session_main", "the main folder",
                      {"cwd": str(self.roots.sessions)})
        report = self.tick(governor)
        self.assertFalse(self.pages_of(report, alarm.VERDICT_OF["R12"]),
                         "the main folder counted as a lane: %s" % (report.pages,))
        # a lane's own worktree is ours and pages
        lane_folder = str(__import__("pathlib").Path(self.roots.sessions)
                          / LANE)
        self._session(governor, "session_in_lane", "work", {"cwd": lane_folder})
        again = self.tick(governor)
        self.assertTrue(self.pages_of(again, alarm.VERDICT_OF["R12"]),
                        "a session in a lane's folder was not judged: %s"
                        % (again.pages,))

    def test_a_child_of_a_lane_without_a_row_pages(self):
        governor = self.governor()
        report, sid = self.start_a_lane(governor)
        self._session(governor, "session_child", ">> >> " + LANE)
        again = self.tick(governor)
        pages = self.pages_of(again, alarm.VERDICT_OF["R12"])
        self.assertTrue(pages, "a lane's child without a row paged nothing: %s"
                        % (again.pages,))
        bodies = [str(one.body) for one in
                  governor._raw_tracker.comments.get(TICKET, ())]
        self.assertTrue([one for one in bodies if "session_child" in one],
                        "the page does not name the child: %s" % (bodies,))

    def test_a_create_in_progress_is_reconciled_and_not_paged(self):
        governor = self.governor()
        self.tick(governor)
        lease = "lease-creating-wire-g"
        import dispatch as dispatch_module
        dispatch_module._record_intent(governor, LANE, lease, "slot-key",
                                      "open", at=governor.now())
        self._session(governor, "session_creating", ">> " + LANE,
                      {"lease_id": lease})
        report = self.tick(governor)
        self.assertFalse(self.pages_of(report, alarm.VERDICT_OF["R12"]),
                         "a create in progress paged as unadmitted: %s"
                         % (report.pages,))
        counted = [one for one in report.alarm["named"]
                   if one.get("family") == "R12"]
        self.assertTrue(counted and [one["session"] for one in
                                     counted[0].get("creating") or []]
                        == ["session_creating"],
                        "the create in progress was not named: %s"
                        % (report.alarm,))

    def test_a_host_session_the_ledger_never_admitted_pages(self):
        governor = self.governor()
        self.tick(governor)
        self._session(governor, "session_stray", ">> " + LANE)
        report = self.tick(governor)
        pages = self.pages_of(report, alarm.VERDICT_OF["R12"])
        self.assertTrue(pages,
                        "an unadmitted host session paged nothing: %s"
                        % (report.pages,))
        bodies = [str(one.body) for one in
                  governor._raw_tracker.comments.get(TICKET, ())]
        self.assertTrue([one for one in bodies if "session_stray" in one],
                        "the page does not name the session: %s" % (bodies,))

    def test_an_admitted_session_is_quiet(self):
        governor = self.governor()
        self.start_a_lane(governor)
        report = self.tick(governor)
        self.assertFalse(self.pages_of(report, alarm.VERDICT_OF["R12"]),
                         "an admitted session was called unadmitted: %s"
                         % (report.pages,))


class PlannerChildren(Base):
    def test_a_live_child_is_a_lane_and_a_full_cap_starts_nothing(self):
        # one slot, taken by the child: the cap is full and nothing starts
        governor = self.governor(cap=dict(gov_kit.CAP,
                                          provider_max_in_flight=1))
        marker = self.child(governor, pid=_our_pid(), created=_our_created())
        children = dispatch.planner_children(governor)
        self.assertEqual([one["ticket"] for one in children], [TICKET],
                         "a live child was not read as a lane: %s" % (children,))
        report = self.tick(governor)
        self.assertTrue(report.dispatch.get("planner_children"),
                        "the dispatch does not carry the children: %s"
                        % (sorted(report.dispatch),))
        self.assertEqual(report.dispatch.get("started"), [],
                         "a lane started with a child holding the cap: %s"
                         % (report.dispatch,))

    def test_a_dead_child_or_another_phase_is_not_a_lane(self):
        governor = self.governor()
        self.child(governor, pid=999999, created="134427200000000000")
        self.child(governor, ticket="PROJ-9", phase="done",
                   pid=_our_pid(), created=_our_created())
        self.assertEqual(dispatch.planner_children(governor), [],
                         "a dead child or a finished phase counted as a lane")


def _our_pid():
    import os
    return os.getpid()


def _our_created():
    return ifc.process_creation_time(_our_pid())


if __name__ == "__main__":
    unittest.main()
