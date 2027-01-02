#!/usr/bin/env python3
"""The owner's word on the shipped surfaces (S4-repairs-review Part A).

A-1: `ops.py resolve --source <comment>` is settled only by the **owner's own
comment**, read from the tracker at the moment of the act (the owner channel's
one guard `owner_channel.owner_source`): it exists on the ticket, its author is
the project's owner account, and it names the conflict or the ruling.

A-2: the owner's SCOPE act on a ticket writes its `kind='scope'` ruling, in the
wording `closure_scope` reads; the whole chain runs through real ticks — the
comment, the ruling, a change outside it refused, two relays that differ held,
the owner's comment settling, the start — and a conflict on a ruling no ticket
names is paged once.

A-3: the kept brief is hashed by its exact bytes; A-4: the command refuses empty
arguments itself; A-5: a replay of the same relay answers success.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_o16_owner_word.py" -v
"""
import json
import os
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
import owner_channel  # noqa: E402
from gov_kit import GovCase, PROJECT  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"
SCOPE_TEXT = "SCOPE PROJ-1: packages/arguspilot/**"
ONE = "the owner's scope words, as one session passed them on"
OTHER = "the owner's scope words, changed by the second session"
OPS = _PKG / "ops.py"


class Base(GovCase):
    def project(self):
        body = dict(PROJECT)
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

    def comment(self, body, author=OWNER, comment_id="1001"):
        self.governor._raw_tracker.comments.setdefault(TICKET, []).append(
            ifc.Comment(str(comment_id), author, "2026-12-26T00:00:00",
                        body=body, key=TICKET))
        return "jira:comment:%s" % (comment_id,)

    def own_page(self):
        """A hold item on the target's ticket: its page states our account."""
        self.register.place_hold("PROJ-1", "wait for the owner",
                                 "jira:comment:500",
                                 [ifc.HoldPredicate("at_green", at_id="AT-1")])
        # a second item that stays held: the platform's own account stays
        # readable from the page it wrote, which the owner guard reads
        self.register.place_hold("ticket:PROJ-2", "another wait",
                                 "jira:comment:501",
                                 [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def submit(self, verb, sid="sess-1", **payload):
        return ops.submit(str(self.roots.state), verb, sid=sid,
                          spool_root=str(self.roots.spool), payload=payload)

    def answers(self, governor):
        conn = governor.store().connection()
        out = []
        for row in conn.execute("SELECT verb, state, answer FROM spool_requests "
                                "ORDER BY rowid"):
            try:
                body = json.loads(row["answer"] or "{}")
            except ValueError:
                body = {}
            out.append({"verb": row["verb"], "state": row["state"],
                        "answer": body})
        return out

    def decision(self, report, key="t-1"):
        for state in ("refused", "no_start", "started", "ready", "running"):
            for one in report.dispatch.get(state) or ():
                if one.get("target") == key:
                    return state, one
        return None, {}

    def started(self, report):
        return [one.get("target") for one in report.dispatch.get("started") or ()]


class OwnerScope(Base):
    def test_the_owners_scope_act_writes_its_ruling_and_the_change_outside_is_refused(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)                        # the hold's page (the floor)
        self.comment(SCOPE_TEXT, comment_id="1001")
        report = self.tick(governor)
        conn = governor.store().connection()
        row = conn.execute("SELECT id, kind, text FROM rulings "
                           "WHERE kind='scope'").fetchone()
        self.assertIsNotNone(row, "the owner's SCOPE act wrote no scope ruling")
        self.assertEqual(row["text"], SCOPE_TEXT, row["text"])
        import closure_scope
        newest = closure_scope.newest_scope_ruling(self.register, TICKET)
        self.assertEqual(newest["id"], row["id"])
        # a change outside the ruled scope is refused by the scope's own rule
        with self.assertRaises(closure_scope.ScopeRefused) as seen:
            closure_scope.dispatch_verdict(
                self.register, TICKET, scope_ruling=row["id"],
                changed=["docs/outside-the-scope.md"])
        self.assertEqual(getattr(seen.exception, "code", None),
                         closure_scope.SCOPE_OUTSIDE, seen.exception)

    def test_a_withdrawal_act_writes_its_scope_ruling_too(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.comment("WITHDRAW SCOPE PROJ-1", comment_id="1002")
        self.tick(governor)
        conn = governor.store().connection()
        row = conn.execute("SELECT id, kind, text FROM rulings "
                           "WHERE kind='scope'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["text"], "WITHDRAW SCOPE PROJ-1")


class Chain(Base):
    def chain_to_conflict(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)                        # the hold's page
        # the act's own id: its comment id and the line its act stands on
        ruling = "ruling-1001-1"
        for sid, text in (("sess-alpha", ONE), ("sess-beta", OTHER)):
            self.submit("relay", sid=sid, ruling=ruling, seq=1, text=text,
                        session_name=">> s4/worker")
        self.comment(SCOPE_TEXT, comment_id="1001")
        # the tick stores the relays and the SCOPE act writes the ruling; the
        # hold's release lands in the owner stage, so the next dispatch reads
        # the open conflict (a bounded read: three ticks at most)
        self.tick(governor)
        report = None
        for _ in range(3):
            report = self.tick(governor)
            if (self.decision(report)[1] or {}).get("code") == "relay_conflict":
                break
        return governor, ruling, report

    def test_two_relays_that_differ_hold_the_ticket_and_the_owner_settles(self):
        governor, ruling, report = self.chain_to_conflict()
        state, one = self.decision(report)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        self.assertIn(ruling, one.get("detail") or "", one)
        conflict = self.register.conflicts(open_only=True)[0]["id"]
        source = self.comment("RESOLVE %s relay-sess-alpha-1" % conflict,
                              comment_id="1002")
        self.submit("resolve", conflict=conflict, holds="relay-sess-alpha-1", source=source,
                    reason="the owner's own comment says which side holds")
        report = self.tick(governor)
        self.assertEqual(self.register.conflicts(open_only=True), [])
        self.assertIn("t-1", self.started(report), report.dispatch["started"])

    def test_a_fabricated_source_holds_and_an_agent_comment_holds(self):
        governor, ruling, report = self.chain_to_conflict()
        conflict = self.register.conflicts(open_only=True)[0]["id"]
        for source, cid, author in (("jira:comment:999999999", None, None),
                                    (None, "1003", MINE),
                                    (None, "1004", OWNER)):
            if cid:
                source = self.comment(
                    "RESOLVE %s relay-sess-alpha-1" % conflict
                    if author == MINE else "A word on something else.", author,
                    comment_id=cid)
            self.submit("resolve", conflict=conflict, holds="relay-sess-alpha-1",
                        source=source, reason="a typed source")
            self.tick(governor)
            self.assertEqual(len(self.register.conflicts(open_only=True)), 1,
                             "%r closed a conflict" % (source,))
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        self.assertNotIn("t-1", self.started(report))

    def test_a_conflict_on_a_ruling_no_ticket_names_is_paged_once(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        self.tick(governor)
        for sid, text in (("sess-alpha", ONE), ("sess-beta", OTHER)):
            self.submit("relay", sid=sid, ruling="RULING-NO-TICKET", seq=1,
                        text=text)
        report = self.tick(governor)
        tags = [row for row in report.pages or ()
                if row.get("code") == "relay_conflict_unclaimed"]
        self.assertEqual(len(tags), 1, report.pages)
        posted = [one for one in self.governor._raw_tracker.read_comments(TICKET)
                  if "relay_conflict_unclaimed" in str(one.body or "")]
        self.assertEqual(len(posted), 1, posted)
        self.tick(governor)
        again = [one for one in self.governor._raw_tracker.read_comments(TICKET)
                 if "relay_conflict_unclaimed" in str(one.body or "")]
        self.assertEqual(len(again), 1, "the unclaimed conflict paged again")


class Command(Base):
    def test_empty_arguments_are_refused_by_the_command(self):
        for verb in ("relay", "resolve"):
            done = subprocess.run(
                [sys.executable, str(OPS), verb, "--state", str(self.roots.state),
                 "--spool", str(self.roots.spool)],
                capture_output=True, text=True, encoding="utf-8", timeout=120)
            self.assertNotEqual(done.returncode, 0, (verb, done.stdout))
            body = json.loads(done.stdout)
            self.assertFalse(body.get("ok"), body)
            self.assertEqual(body.get("code"), "argument_missing", body)

    def test_a_replay_of_the_same_relay_answers_success(self):
        governor = self.build()
        self.own_page()
        self.tick(governor)
        # the row committed, the request not yet answered: a crash and a replay
        self.register.record_relay(ifc.Relay(
            relay_id="relay-sess-1-1", session_id="sess-1",
            session_name="sess-1", seq=1, ruling_claimed="SCOPE-1",
            text=ONE, text_hash=""))
        self.submit("relay", ruling="SCOPE-1", seq=1, text=ONE)
        self.tick(governor)
        answers = [one for one in self.answers(governor)
                   if one["verb"] == "relay"]
        self.assertEqual(len(answers), 1, answers)
        self.assertTrue(answers[0]["answer"].get("ok"),
                        answers[0]["answer"])
        payload = answers[0]["answer"].get("payload") or {}
        self.assertTrue(payload.get("replay"), answers[0]["answer"])
        conn = governor.store().connection()
        rows = conn.execute("SELECT COUNT(*) FROM relays WHERE session_id=? "
                            "AND seq=1", ("sess-1",)).fetchone()[0]
        self.assertEqual(rows, 1, "a replay wrote a second row")


class KeptBrief(unittest.TestCase):
    """A-3: the kept brief is hashed by its exact bytes, not the frozen rule."""

    TEXT = ("# the brief\n\n1. Read the two files.\n2. Write the answer.\n")
    LIMITS = {"timeout_s": "60"}

    def test_a_bom_and_crlf_rewrite_of_the_kept_file_is_caught(self):
        from test_run_lease import Harness, _temp
        import brief as brief_mod
        import run_lease
        real = brief_mod.write

        def tampered(*args, **kwargs):
            written = real(*args, **kwargs)
            data = written.path.read_bytes()
            changed = bytes([0xEF, 0xBB, 0xBF]) + data.replace(bytes([10]), bytes([13, 10]))
            written.path.write_bytes(changed)
            return written

        with _temp(prefix="brief-bytes-") as tmp:
            work = Harness(tmp)
            work.ready()
            brief_mod.write = tampered
            try:
                with self.assertRaises(run_lease.RunRefused) as seen:
                    run_lease.start(**work.settings(
                        out=work.root / "out", brief_text=self.TEXT,
                        session_id="s-1", output_file="report.json",
                        limits=dict(self.LIMITS),
                        argv=work.child() + ["{brief}"]))
            finally:
                brief_mod.write = real
        self.assertEqual(seen.exception.code, "brief_digest_mismatch",
                         seen.exception)


if __name__ == "__main__":
    unittest.main()
