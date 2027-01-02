#!/usr/bin/env python3
"""S4-O25: the owner's word is one line, on the right host, after the thing.

J-1: a comment is a yes only when a line of it is exactly the act's own form
(`RESOLVE <conflict> <relay>`, `DECIDE <grant> active|revoked`,
`MET <ruling>: <evidence>`), written after the thing it decides, with the
platform prefix checked and names compared whole; the operator's request only
points at the comment.

J-7: a replay of a relay with other claimed words is not a replay, and the
shipped command refuses a sequence that is not a positive whole number and a
source that is not a platform comment id.

J-8: a WITHDRAW ruling names its ticket like a SCOPE one, and the resolve answer
states the relay that holds.

Run: python -m unittest test_s4_o25_owner_word -v
"""
import json
import subprocess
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
from gov_kit import GovCase, PROJECT, TARGET  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"
ONE = "the owner's scope words, as one session passed them on"
OTHER = "the owner's scope words, changed by the second session"
OPS = _PKG / "ops.py"


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", project="PROJ",
                               owner=OWNER)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def build(self, **over):
        if not hasattr(self, "_gov") or self._gov is None:
            over.setdefault("project", self.project())
            self._gov = GovCase.governor(self, **over)
            self._gov._raw_tracker.author = MINE
        return self._gov

    @property
    def governor(self):
        return self.build()

    @property
    def register(self):
        return self.governor.register()

    def comment(self, body, author=OWNER, comment_id="1001", ticket=TICKET,
                at="2026-12-26T00:00:00"):
        self.governor._raw_tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), author, at, body=body, key=ticket))
        return "jira:comment:%s" % (comment_id,)

    def own_page(self):
        """Holds whose pages state the governor's account to the guard."""
        self.register.place_hold("PROJ-1", "wait for the owner",
                                 "jira:comment:500",
                                 [ifc.HoldPredicate("at_green", at_id="AT-1")])
        self.register.place_hold("ticket:PROJ-2", "another wait",
                                 "jira:comment:501",
                                 [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def page_elsewhere(self):
        """One hold on another ticket: the account is readable, t-1 is free."""
        self.register.place_hold("ticket:PROJ-2", "another wait",
                                 "jira:comment:501",
                                 [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def scope_ruling(self, ruling_id="SCOPE-1", source="jira:comment:1001",
                     text="SCOPE PROJ-1: packages/arguspilot/**"):
        return self.register.record_ruling(ifc.Ruling(
            ruling_id=ruling_id, kind="scope", text=text, text_hash="",
            source_id=source, author_kind="owner",
            created_at="2026-12-20T09:00:00"))

    def relay(self, relay_id, session, seq, text, ruling="SCOPE-1"):
        return self.register.record_relay(ifc.Relay(
            relay_id=relay_id, session_id=session, session_name=session,
            seq=seq, ruling_claimed=ruling, text=text, text_hash=""))

    def submit(self, verb, sid="sess-1", **payload):
        return ops.submit(str(self.roots.state), verb, sid=sid,
                          spool_root=str(self.roots.spool), payload=payload)

    def answers(self, governor, verb):
        conn = governor.store().connection()
        out = []
        for row in conn.execute("SELECT verb, state, answer FROM spool_requests "
                                "ORDER BY rowid"):
            if row["verb"] != verb:
                continue
            try:
                body = json.loads(row["answer"] or "{}")
            except ValueError:
                body = {}
            out.append({"verb": row["verb"], "state": row["state"],
                        "answer": body})
        return out

    def started(self, report):
        return [one.get("target") for one in report.dispatch.get("started") or ()]

    def decision(self, report, key="t-1"):
        for state in ("refused", "no_start", "started", "ready", "running"):
            for one in report.dispatch.get(state) or ():
                if one.get("target") == key:
                    return state, one
        return None, {}

    def held_conflict(self):
        self.scope_ruling()
        governor = self.build()
        self.page_elsewhere()
        self.relay("relay-a", "s-a", 1, ONE)
        self.relay("relay-b", "s-b", 1, OTHER)
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        return governor, self.register.conflicts(open_only=True)[0]["id"]


class Resolve(Base):
    """J-1: the owner's own line, not a mood found among prose."""

    def test_a_negative_comment_and_a_wrong_host_resolve_nothing(self):
        governor, conflict = self.held_conflict()
        # (a) a sentence about the conflict is not the act, whatever it says
        source = self.comment(
            "Do NOT resolve %s, keep it held! Never pick sess-b." % conflict,
            comment_id="1002")
        self.submit("resolve", conflict=conflict, holds="relay-b",
                    source=source, reason="a sentence is not the act")
        self.tick(governor)
        self.assertEqual(len(self.register.conflicts(open_only=True)), 1,
                         "a sentence closed the conflict")
        # (b) the right line on the wrong host is not this platform's comment
        self.comment("RESOLVE %s relay-a" % conflict, comment_id="1003")
        self.submit("resolve", conflict=conflict, holds="relay-a",
                    source="github:comment:1003", reason="wrong host")
        self.tick(governor)
        self.assertEqual(len(self.register.conflicts(open_only=True)), 1,
                         "a wrong host closed the conflict")
        # (c) the right line on the right host, after the ruling, is the act
        source = self.comment("RESOLVE %s relay-a" % conflict, comment_id="1004")
        self.submit("resolve", conflict=conflict, holds="relay-a",
                    source=source, reason="the owner's own line")
        report = self.tick(governor)
        self.assertEqual(self.register.conflicts(open_only=True), [])
        self.assertIn("t-1", self.started(report), report.dispatch["started"])
        answers = self.answers(governor, "resolve")
        self.assertEqual(answers[-1]["answer"].get("payload", {}).get("holds"),
                         "relay-a", answers[-1])

    def test_a_line_written_before_the_ruling_resolves_nothing(self):
        governor, conflict = self.held_conflict()
        # the ruling's own source is comment 1001: 777 was written before it
        self.comment("RESOLVE %s relay-a" % conflict, comment_id="777",
                     at="2020-01-01T00:00:00")
        self.submit("resolve", conflict=conflict, holds="relay-a",
                    source="jira:comment:777", reason="a word from before")
        self.tick(governor)
        self.assertEqual(len(self.register.conflicts(open_only=True)), 1,
                         "a comment from before the ruling closed the conflict")

    def test_one_line_names_one_conflict(self):
        governor = self.build()
        self.page_elsewhere()
        self.tick(governor)
        first = self.scope_ruling("SCOPE-1", text="SCOPE PROJ-1: core/**")
        second = self.scope_ruling("SCOPE-2", source="jira:comment:1101",
                                   text="SCOPE PROJ-1: docs/**")
        self.relay("relay-a1", "s-a1", 1, ONE, "SCOPE-1")
        self.relay("relay-b1", "s-b1", 1, OTHER, "SCOPE-1")
        self.relay("relay-a2", "s-a2", 1, ONE, "SCOPE-2")
        self.relay("relay-b2", "s-b2", 1, OTHER, "SCOPE-2")
        self.tick(governor)
        open_before = {row["ruling_claimed"]: row["id"]
                       for row in self.register.conflicts(open_only=True)}
        self.assertEqual(set(open_before), {"SCOPE-1", "SCOPE-2"},
                         open_before)
        source = self.comment(
            "RESOLVE %s relay-a1" % open_before["SCOPE-1"], comment_id="1200")
        for ruling in ("SCOPE-1", "SCOPE-2"):
            conflict = open_before[ruling]
            payload = {"conflict": conflict, "holds": "relay-a1"
                       if ruling == "SCOPE-1" else "relay-a2",
                       "source": source, "reason": "one line, one conflict"}
            self.submit("resolve", **payload)
        self.tick(governor)
        open_after = {row["ruling_claimed"] for row in
                      self.register.conflicts(open_only=True)}
        self.assertEqual(open_after, {"SCOPE-2"},
                         "one line resolved a conflict it does not name")


class Command(Base):
    """J-7(b): the shipped command refuses what the tick can only refuse later."""

    def cli(self, *arguments):
        return subprocess.run(
            [sys.executable, str(OPS), *arguments,
             "--state", str(self.roots.state),
             "--db", str(self.roots.db),
             "--spool", str(self.roots.spool)],
            capture_output=True, text=True, encoding="utf-8", timeout=120)

    def test_a_sequence_that_is_not_positive_and_a_bogus_source_are_refused(self):
        for seq in ("0", "-5"):
            done = self.cli("relay", "--ruling", "R1", "--seq", seq,
                            "--text", "hello")
            self.assertNotEqual(done.returncode, 0, (seq, done.stdout))
            self.assertEqual(json.loads(done.stdout).get("code"),
                             "argument_missing", (seq, done.stdout))
        done = self.cli("resolve", "--conflict", "RC-1", "--holds", "relay-a",
                        "--source", "not-a-source", "--reason", "x")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertEqual(json.loads(done.stdout).get("code"),
                         "request_invalid", done.stdout)


class Replay(Base):
    """J-7(a): the claimed words are part of the relay's identity."""

    def test_a_replay_with_another_ruling_is_not_the_same_relay(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.register.record_relay(ifc.Relay(
            relay_id="relay-sess-1-1", session_id="sess-1",
            session_name="sess-1", seq=1, ruling_claimed="SCOPE-1",
            text=ONE, text_hash=""))
        self.submit("relay", ruling="SCOPE-2", seq=1, text=ONE)
        self.tick(governor)
        answers = self.answers(governor, "relay")
        self.assertEqual(len(answers), 1, answers)
        body = answers[0]["answer"]
        self.assertFalse(body.get("ok"), body)
        self.assertEqual(body.get("code"), "duplicate_event", body)
        conn = governor.store().connection()
        rows = conn.execute("SELECT COUNT(*) FROM relays WHERE session_id=? "
                            "AND seq=1", ("sess-1",)).fetchone()[0]
        self.assertEqual(rows, 1, "a replay with another ruling wrote a row")


class Withdraw(Base):
    """J-8: a WITHDRAW ruling names its ticket, and the answer names the relay."""

    def test_a_withdraw_ruling_names_its_ticket(self):
        governor = self.build()
        self.page_elsewhere()
        self.scope_ruling("SCOPE-W", source="jira:comment:1001",
                          text="WITHDRAW SCOPE PROJ-9")
        self.relay("relay-a", "s-a", 1, ONE, "SCOPE-W")
        self.relay("relay-b", "s-b", 1, OTHER, "SCOPE-W")
        report = self.tick(governor)
        tags = [row for row in report.pages or ()
                if row.get("code") == "relay_conflict_unclaimed"]
        self.assertEqual(tags, [], "a named ruling was paged as unclaimed")
        conflict = self.register.conflicts(open_only=True)[0]["id"]
        source = self.comment("RESOLVE %s relay-a" % conflict,
                              comment_id="9001", ticket="PROJ-9")
        self.submit("resolve", conflict=conflict, holds="relay-a",
                    source=source, reason="the owner's line on the ticket")
        self.tick(governor)
        self.assertEqual(self.register.conflicts(open_only=True), [])
        answers = self.answers(governor, "resolve")
        self.assertEqual(answers[-1]["answer"].get("payload", {}).get("holds"),
                         "relay-a", answers[-1])


class Spent(Base):
    """J-1: one comment line is one act, and it is spent."""

    def test_a_decide_line_that_already_acted_is_spent(self):
        import grant_register
        governor = self.build()
        self.own_page()
        self.tick(governor)
        source = self.comment("DECIDE G-held-1 active", comment_id="7001")
        register = governor.register()
        register.record_grant(ifc.Grant(
            "G-held-1", TICKET, "active", "jira:comment:701",
            "owner_comment"))
        store = governor.store()
        conn = store.connection()
        with store.unit(conn):
            grant_register.hold_active_grants(
                store, conn, "2026-12-26T00:00:00", "drill-1")
        self.submit("decide-grant", grant="G-held-1", decision="active",
                    source=source, reason="the owner's word")
        self.tick(governor)
        self.assertEqual(register.grant("G-held-1").state, "active",
                         self.answers(governor, "decide-grant"))
        with store.unit(conn):                 # a later restore holds it again
            grant_register.hold_active_grants(
                store, conn, "2026-12-26T01:00:00", "drill-2")
        self.assertEqual(register.grant("G-held-1").state, "OUTCOME_UNKNOWN")
        self.submit("decide-grant", grant="G-held-1", decision="active",
                    source=source, reason="the owner's word")
        self.tick(governor)
        answers = self.answers(governor, "decide-grant")
        self.assertEqual(answers[-1]["answer"].get("code"), "duplicate_event",
                         answers[-1])
        self.assertEqual(register.grant("G-held-1").state, "OUTCOME_UNKNOWN",
                         "a spent line settled the re-held grant")


if __name__ == "__main__":
    unittest.main()
