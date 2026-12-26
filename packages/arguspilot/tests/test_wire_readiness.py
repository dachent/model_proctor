#!/usr/bin/env python3
"""WIRE-A package 1 — TRK-1 through the real governor tick.

The governor's configuration names a CFG-1 project (`project`); the tick then
reads the board through `core/readiness.py` before any target decides, and:

  * a ticket the board calls blocked, unreadable or in a cycle starts nothing,
    and the reason the board gave is the reason the tick names;
  * a board with no ready work is BLOCKED: one page for that board, no loop, and
    the next tick on the same board posts nothing again;
  * one bad ticket does not stop the others, and a governor whose config names
    no project wires nothing and says so (the clean twin of the whole package).

Every test starts the governor the way it ships (`tick.Governor(config)`, the
`fake` adapter family, the default clock) — `gov_kit.GovCase`.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_wire_readiness.py" -v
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

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402

TICKET = adapter_doubles.TICKET
OTHER = "PROJ-11"           # the fake tracker's unreadable ticket
PLAN = ("## Implementation Plan\n"
        "Status: APPROVED\n"
        "1. Read the fixture.\n"
        "2. Answer with a refusal.\n")

#: The project the governor is told to enforce. The statuses are its own words:
#: the fake tracker speaks the seeded ones ("In Progress", "CODING", "DONE").
PROJECT = {
    "schema": "bvh.project-config/v1",
    "project_id": "proj-wire",
    "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                "project": "DEMO",
                "statuses": {"workable": ["In Progress", "CODING"],
                             "done": ["DONE"], "held": ["BLOCKED"]}},
    "code": {"host": "fixture-host", "repo": "org/name"},
    "selection": {"keys": [TICKET]},
    "plan_home": {"kind": "comment"},
    "verification": {"trusted_commands": [["make"]]},
    "settings": {"release_refs": []},
    "policy": {},
    "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
}


def target(key="t-1", lane="s7a/lane-a", ticket=TICKET):
    return {"key": key, "lane": lane, "repo": "example/assignment",
            "tracker_ticket": ticket, "base_ref": adapter_doubles.BASE_REF,
            "data_policy": {"scan": "secret-engine/v1", "fail_closed": True},
            "selection": {"keys": [ticket]}}


def project(**over):
    body = json.loads(json.dumps(PROJECT))
    for name, value in over.items():
        body[name] = value
    return body


def seed_owner_plan(case, governor, ticket=TICKET, body=PLAN):
    """PLN-2's own path: an owner plan in the home, recorded as it stands."""
    import plan_home
    store = governor.store()
    if case.conn.execute("SELECT 1 FROM tickets WHERE key=?",
                         (ticket,)).fetchone() is None:
        store.create_ticket(case.conn, ticket, "the fixture ticket", at="")
    tracker = governor._raw_tracker
    tracker.plans[ticket] = ifc.PlanView("comment:1", plan_home.digest_of(body),
                                        "v1", body)
    tracker.comments[ticket] = [ifc.Comment(comment_id="1",
                                            author_id="acct-owner",
                                            at="2026-12-23T00:00:00", body=body)]
    return plan_home.existing_or_draft(
        governor.tracker, governor.store(), case.conn, ticket,
        {"kind": "comment", "allowed_authors": ["acct-owner"]})


class Ready(GovCase):
    """The clean twin: a board with work starts it, and one reading is recorded."""

    def test_a_ready_ticket_starts_and_the_board_is_recorded_once(self):
        governor = self.governor(project=project())
        seed_owner_plan(self, governor)
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual([one["target"] for one in body["started"]], ["t-1"],
                         body)
        self.assertEqual(body["readiness"]["status"], "READY", body["readiness"])
        self.assertEqual([one["key"] for one in body["readiness"]["ready"]],
                         [TICKET])
        rows = [row for row in gov_kit.events(self.conn, "readiness")
                if row["entity_id"] == "proj-wire"]
        self.assertEqual(len(rows), 1, "one reading, one event")
        self.assertEqual(json.loads(rows[0]["payload"])["digest"],
                         body["readiness"]["digest"])
        second = self.tick(governor)
        rows = [row for row in gov_kit.events(self.conn, "readiness")
                if row["entity_id"] == "proj-wire"]
        self.assertEqual(len(rows), 1, "the same board is not a new fact")

    def test_no_project_starts_nothing_and_names_it(self):
        # the lead's ruling: an unguarded dispatch is refused, never run
        report = self.tick(self.governor(project=None))
        self.assertEqual(report.dispatch["started"], [], report.dispatch)
        self.assertEqual(report.dispatch["refused"][0]["target"], "t-1")
        self.assertEqual(report.dispatch["refused"][0]["code"], "project_missing")
        self.assertIsNone(report.dispatch.get("readiness"),
                          "no project, no board reading")
        self.assertEqual(report.dispatch["lanes"].get("s7a/lane-a", {}).get(
            "state"), "NONE")

    def test_no_project_and_no_targets_may_go_without(self):
        report = self.tick(self.governor(project=None, targets=[]))
        self.assertEqual(report.dispatch["targets"], [])
        self.assertIsNone(report.dispatch.get("readiness"))


class Blocked(GovCase):
    """A ticket the board blocks starts nothing, and carries the board's reason."""

    def test_a_blocker_that_is_not_complete_starts_nothing(self):
        governor = self.governor(project=project())
        seed_owner_plan(self, governor)
        # the ticket now waits on a ticket nobody can read: offboard, unknown
        self.roots_tracker(governor).tickets[TICKET] = ifc.TicketView(
            TICKET, "In Progress", 0, dependencies=("PROJ-7",))
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual(body["started"], [], body)
        self.assertEqual(self.host(governor).sessions, {})
        (one,) = [row for row in body["no_start"] if row["target"] == "t-1"]
        self.assertEqual(one["code"], "readiness_blocker_unknown", one)
        self.assertEqual(one["readiness"]["blocker"], "PROJ-7")
        self.assertIn("PROJ-7", one["detail"])

    def test_a_cycle_starts_nothing_and_the_reason_is_the_cycle(self):
        governor = self.governor(project=project())
        seed_owner_plan(self, governor)
        for key, dependency in ((TICKET, "PROJ-3"), ("PROJ-3", TICKET)):
            self.roots_tracker(governor).tickets[key] = ifc.TicketView(
                key, "CODING", 0, dependencies=(dependency,))
        report = self.tick(governor)
        body = report.dispatch
        self.assertEqual(body["started"], [], body)
        (one,) = [row for row in body["no_start"] if row["target"] == "t-1"]
        self.assertEqual(one["code"], "readiness_cycle", one)
        self.assertIn(" -> ", one["detail"])
        self.assertEqual(body["state"], "blocked", body["state"])

    def test_an_unreadable_ticket_starts_nothing_and_the_other_lane_starts(self):
        documents = [target(), target("t-2", "s7a/lane-b", OTHER)]
        body = project()
        body["selection"] = {"keys": [TICKET, OTHER]}
        governor = self.governor(project=body, targets=documents)
        seed_owner_plan(self, governor)
        report = self.tick(governor)
        dispatch = report.dispatch
        self.assertEqual([one["target"] for one in dispatch["started"]], ["t-1"],
                         dispatch)
        (one,) = [row for row in dispatch["no_start"] if row["target"] == "t-2"]
        # W6 reads the ticket before any board is asked, and names its refusal;
        # the board is still READY for the other lane (one bad item, one fault)
        self.assertEqual(one["code"], ifc.ADAPTER_UNKNOWN, one)
        self.assertIn("cannot be read", one["detail"])
        self.assertEqual(dispatch["readiness"]["status"], "READY",
                         "one bad ticket does not stop the board")

    def test_a_board_that_cannot_be_read_starts_nothing_and_the_tick_goes_on(self):
        governor = self.governor(project=project())
        seed_owner_plan(self, governor)

        def broken(query):
            raise ifc.InterfaceRefused("TrackerAdapter", "list_ready",
                                       ifc.ADAPTER_REFUSED,
                                       "the board answered 403")

        self.roots_tracker(governor).list_ready = broken
        report = self.tick(governor)
        dispatch = report.dispatch
        self.assertEqual(dispatch["started"], [], dispatch)
        self.assertEqual(dispatch["readiness"]["status"], "BLOCKED")
        # readiness names an adapter's refusal as its own fact (403 = blocked,
        # never "empty", never ready)
        self.assertEqual(dispatch["readiness"]["reason"], "adapter_refused")
        self.assertEqual(dispatch["state"], "blocked", dispatch["state"])
        self.assertTrue(gov_kit.events(self.conn, "tick"),
                        "the tick record is written anyway")

    # -- helpers --------------------------------------------------------
    @staticmethod
    def roots_tracker(governor):
        return governor._raw_tracker


class NoWork(GovCase):
    """No ready work: BLOCKED, named, one page, no loop."""

    def test_no_ready_work_is_blocked_and_paged_once_for_the_same_board(self):
        governor = self.governor(project=project())
        seed_owner_plan(self, governor)
        self.roots_tracker(governor).tickets[TICKET] = ifc.TicketView(
            TICKET, "CODING", 0, dependencies=("PROJ-7",))
        first = self.tick(governor)
        body = first.dispatch
        self.assertEqual(body["state"], "blocked", body["state"])
        self.assertEqual(body["started"], [])
        pages = [one for one in first.pages
                 if one.get("code") == "readiness_no_ready_work"]
        self.assertEqual(len(pages), 1, first.pages)
        self.assertEqual(pages[0]["state"], "delivered", pages[0])
        comments = [one for one in
                    (self.roots_tracker(governor).comments.get(TICKET) or [])
                    if "no ready work" in one.body]
        self.assertEqual(len(comments), 1, "one page for one condition")
        # the same board again: the condition is the same one, so no new post —
        # the page path looks its key up and finds the delivery it already made
        second = self.tick(governor)
        self.assertTrue(all(one.get("key") == pages[0]["key"]
                            for one in second.pages
                            if one.get("code") == "readiness_no_ready_work"))
        self.assertEqual(
            len([one for one in
                 (self.roots_tracker(governor).comments.get(TICKET) or [])
                 if "no ready work" in one.body]), 1,
            "a second tick on the same board posts nothing")
        self.assertEqual(second.dispatch["started"], [], "and no loop")

    @staticmethod
    def roots_tracker(governor):
        return governor._raw_tracker


if __name__ == "__main__":
    unittest.main()
