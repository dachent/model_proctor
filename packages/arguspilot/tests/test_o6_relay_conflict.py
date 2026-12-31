#!/usr/bin/env python3
"""AUT-2 R23 at the shipped surfaces: a session's relayed words, and the brake.

Three nodes, one per clause of the plan's line 162:

  * ENTRY — `ops.submit(..., "relay")` writes the spool request and the governor's
    tick stores it as the register's own relay (session id, sequence, ruling);
  * BRAKE — a ticket whose newest owner scope ruling is passed on by two relays
    with different words does not start, the refusal names the ruling and both
    relays, and it pages once; another ticket starts, and two relays with the
    *same* words start it;
  * WAY OUT — the owner's own source resolves the conflict (`ops.submit(...,
    "resolve")`) and the ticket starts on the next tick; an agent's session id
    resolves nothing and the ticket stays held.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_o6_relay_conflict.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import ops  # noqa: E402
from gov_kit import GovCase, TARGET  # noqa: E402

TICKET = adapter_doubles.TICKET
SCOPE = "SCOPE PROJ-1: packages/arguspilot/**\n"
ONE = "the owner's scope words, as one session passed them on"
OTHER = "the owner's scope words, changed by the second session"


class Base(GovCase):
    def setUp(self):
        super().setUp()
        self._gov = None

    OWNER = "000000000000000000000001"
    MINE = "svc-agent"

    def project(self):
        body = dict(__import__("gov_kit").PROJECT)
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ",
                               owner=self.OWNER)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def build(self, **over):
        if self._gov is None:
            over.setdefault("project", self.project())
            self._gov = GovCase.governor(self, **over)
            self._gov._raw_tracker.author = self.MINE
        return self._gov

    def owner_comment(self, body, author=None, comment_id="9001"):
        self.governor._raw_tracker.comments.setdefault(
            __import__("adapter_doubles").TICKET, []).append(
            ifc.Comment(str(comment_id), author or self.OWNER,
                        "2026-12-26T00:00:00", body=body,
                        key=__import__("adapter_doubles").TICKET))
        return "jira:comment:%s" % (comment_id,)

    @property
    def governor(self):
        return self.build()

    @property
    def register(self):
        return self.governor.register()

    def submit(self, verb, **payload):
        return ops.submit(str(self.roots.state), verb, sid="sess-1",
                          spool_root=str(self.roots.spool), payload=payload)

    def scope_ruling(self, ruling_id="SCOPE-1", source="jira:comment:1001"):
        return self.register.record_ruling(ifc.Ruling(
            ruling_id=ruling_id, kind="scope", text=SCOPE, text_hash="",
            source_id=source, author_kind="owner",
            created_at="2026-12-20T09:00:00"))

    def relay(self, register, relay_id, session, seq, text,
              ruling="SCOPE-1"):
        return register.record_relay(ifc.Relay(
            relay_id=relay_id, session_id=session, session_name=session,
            seq=seq, ruling_claimed=ruling, text=text, text_hash=""))

    def decision(self, report, key="t-1"):
        for state in ("refused", "no_start", "started", "ready", "running"):
            for one in report.dispatch.get(state) or ():
                if one.get("target") == key:
                    return state, one
        return None, {}

    def started(self, report):
        return [one.get("target") for one in report.dispatch.get("started") or ()]


class Entry(Base):
    def test_a_sessions_passed_on_words_are_stored_as_relayed(self):
        self.scope_ruling()
        governor = self.build()
        self.submit("relay", ruling="SCOPE-1", seq=3, text=ONE,
                    session_name="a name")
        self.tick(governor)
        relays = governor.register().relays()
        self.assertEqual(len(relays), 1, relays)
        one = relays[0]
        self.assertEqual(one.session_id, "sess-1", one)
        self.assertEqual(one.seq, 3, one)
        self.assertEqual(one.ruling_claimed, "SCOPE-1", one)
        self.assertEqual(one.text, ONE, one)
        # a relay approves nothing: no grant and no ruling was written by it
        self.assertEqual(governor.register().grants(TICKET), [])
        self.assertEqual(governor.register().grants("ticket:" + TICKET), [])


class Brake(Base):
    def test_a_disputed_ruling_holds_its_ticket_and_names_it(self):
        self.scope_ruling()
        governor = self.build()
        register = self.register
        self.relay(register, "relay-a", "s-1", 1, ONE)
        self.relay(register, "relay-b", "s-2", 1, OTHER)
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(state, "refused", one)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        self.assertIn("SCOPE-1", one.get("detail") or "", one)
        self.assertIn("relay-a", one.get("detail") or "", one)
        self.assertIn("relay-b", one.get("detail") or "", one)
        self.assertEqual(self.started(report), [], report.dispatch["started"])
        # one page for the condition, not one per read of it
        posted = [one for one in self.tracker(governor).read_comments(TICKET)
                  if "relay_conflict" in str(one.body or "")]
        self.assertEqual(len(posted), 1, posted)
        self.tick(governor)
        again = [one for one in self.tracker(governor).read_comments(TICKET)
                 if "relay_conflict" in str(one.body or "")]
        self.assertEqual(len(again), 1, "the same condition was posted again")

    def test_another_ticket_starts_beside_the_held_one(self):
        second = dict(TARGET, key="t-2", lane="s7a/lane-b",
                      tracker_ticket="PROJ-2",
                      selection={"keys": ["PROJ-2"]})
        governor = self.build(targets=[dict(TARGET), second])
        self.scope_ruling()
        register = self.register
        self.relay(register, "relay-a", "s-1", 1, ONE)
        self.relay(register, "relay-b", "s-2", 1, OTHER)
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        self.assertIn("t-2", self.started(report), report.dispatch["started"])

    def test_two_relays_with_the_same_words_start_the_ticket(self):
        self.scope_ruling()
        governor = self.build()
        register = self.register
        self.relay(register, "relay-a", "s-1", 1, ONE)
        self.relay(register, "relay-b", "s-2", 1, ONE)
        report = self.tick(governor)
        self.assertEqual(register.conflicts(open_only=True), [])
        self.assertIn("t-1", self.started(report), report.dispatch["started"])


class WayOut(Base):
    def hold_and_conflict(self):
        self.scope_ruling()
        governor = self.build()
        register = self.register
        # a page on another ticket: the platform then states the governor's own
        # account (the owner channel reads it from the page it wrote), without
        # gating t-1's own decision
        register.place_hold("ticket:PROJ-2", "wait for the owner",
                            "jira:comment:500",
                            [ifc.HoldPredicate("at_green", at_id="AT-1")])
        self.relay(register, "relay-a", "s-1", 1, ONE)
        self.relay(register, "relay-b", "s-2", 1, OTHER)
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        conflict = register.conflicts(open_only=True)[0]["id"]
        return governor, register, conflict

    def test_the_owners_own_source_resolves_it_and_the_ticket_starts(self):
        governor, register, conflict = self.hold_and_conflict()
        source = self.owner_comment("RESOLVE %s relay-a" % conflict)
        self.submit("resolve", conflict=conflict, holds="relay-a",
                    source=source,
                    reason="the owner's own words say which side holds")
        report = self.tick(governor)
        self.assertEqual(register.conflicts(open_only=True), [])
        self.assertIn("t-1", self.started(report), report.dispatch["started"])

    def test_an_agents_word_resolves_nothing(self):
        governor, register, conflict = self.hold_and_conflict()
        # the agent's own comment carries the owner's line, and its author is
        # not the owner: a line is not an account
        source = self.owner_comment(
            "RESOLVE %s relay-a" % conflict, author=self.MINE,
            comment_id="9002")
        self.submit("resolve", conflict=conflict, holds="relay-a",
                    source=source,
                    reason="an agent says which side holds")
        self.tick(governor)
        self.assertEqual(len(register.conflicts(open_only=True)), 1,
                         "an agent's word closed a conflict")
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        self.assertNotIn("t-1", self.started(report), report.dispatch["started"])


if __name__ == "__main__":
    unittest.main()
