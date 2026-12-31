#!/usr/bin/env python3
"""S4-O33 — the two operator acts, closed against the independent reader (R-1..R-5).

Part R of `S4-repairs-review-4.md` found five holes in `decide-grant` and
`condition-met`. This file is the lane's own reading of them, at the shipped path
(the `ops.py` verbs and the real `Governor.tick()`):

* **R-1** — only the owner's line written **after the restore** decides, and a
  revocation too (the operator may ask; the owner's line does it). A line the
  grant was made from, written before the backup, decides nothing; neither does
  another pre-restore line that merely names the grant.
* **R-2** — the ticket is the request's, checked against the grant's scope
  through the one scope reader: `done:<ticket>:<hash>:<occ>`, `ticket:<ticket>`
  and a bare `<ticket>` all settle on the ticket's own thread.
* **R-3** — a queued act never kills the tick: the spool's held rows are plain
  JSON where they are made, and the act runs once after `accept-restore`.
* **R-4** — a replay answers only while the thing it settled still stands: a
  revoked grant and a closed ruling each refuse.
* **R-5** — the ledger event names the authorizing comment and the tick's time;
  an expired grant is not revived; two live grants on one scope are refused.

The two attacks the reader's Part R already fails on the S4-O25 tree (the
grant's own pre-restore source replayed, and a replay on a revoked grant) stand
in `ClosedByO25`, so the report can show them by the reader's own words.

Run: python -m unittest test_s4_o33_operator_acts -v
"""
import json
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import anchor  # noqa: E402
import durable_tracker  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import state_service  # noqa: E402
from gov_kit import GovCase, PROJECT  # noqa: E402

TICKET = adapter_doubles.TICKET
OWNER = "000000000000000000000001"
MINE = "svc-agent"
OPS = _PKG / "ops.py"
GRANT = "G-held-1"
GRANT2 = "G-held-2"
REASON = "the restore held it; the owner settles it"
REVOKE = "the approval is not wanted any more"
RULING = "DD-O33-1"
CONDITION = "when the 12-06 merge lands"
EVIDENCE = "the 12-06 merge landed"
BEFORE = "2026-12-20T00:00:00"          # before the backup, in the store's time
CLOCK = "2028-06-01T00:00:00Z"          # the tick's own time in R-5(a)


class Base(GovCase):
    def project(self):
        body = json.loads(json.dumps(PROJECT))
        body["tracker"] = dict(body["tracker"], kind="jira", owner=OWNER)
        body["code"] = dict(body["code"], owner="acct-code-owner")
        return body

    def build(self, **over):
        over.setdefault("project", self.project())
        over.setdefault("fake_tracker", str(self.roots.tmp / "tracker.json"))
        governor = GovCase.governor(self, **over)
        governor._raw_tracker.author = MINE
        return governor

    def own_page(self, governor):
        """The holds whose pages state the governor's account to the guard."""
        register = governor.register()
        register.place_hold("PROJ-1", "wait for the owner",
                            "jira:comment:500",
                            [ifc.HoldPredicate("at_green", at_id="AT-1")])
        register.place_hold("ticket:PROJ-2", "another wait",
                            "jira:comment:501",
                            [ifc.HoldPredicate("at_green", at_id="AT-2")])

    def comment(self, governor, body, comment_id=None, author=OWNER,
                ticket=TICKET, at=None):
        """One comment on the named ticket, kept in the file tracker."""
        if comment_id is None:
            self._comment_number = getattr(self, "_comment_number", 2000) + 1
            comment_id = str(self._comment_number)
        tracker = governor._raw_tracker
        tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), author, at or self.after_now(),
                        body=body, key=ticket))
        save = getattr(tracker, "_save", None)
        if save is not None:
            save()
        return "jira:comment:%s" % (comment_id,)

    @staticmethod
    def after_now():
        """A comment time after the rows the test wrote: the act is later."""
        return (datetime.now(timezone.utc).replace(microsecond=0)
                + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")

    def record_grant(self, governor, grant_id, scope=TICKET, source=None,
                     expires_at=None):
        return governor.register().record_grant(ifc.Grant(
            grant_id, scope, "active",
            source or ("jira:comment:7%s" % grant_id[-1:]),
            "owner_comment", expires_at=expires_at))

    def stale_snapshot(self):
        """The store is not held: an old snapshot says no governor runs here."""
        state_service.write_snapshot(self.roots.state, {}, 9,
                                     at="2026-12-01T00:00:00")

    def ops_cli(self, *arguments):
        done = subprocess.run(
            [sys.executable, str(OPS), *arguments,
             "--state", str(self.roots.state),
             "--db", str(self.roots.db),
             "--spool", str(self.roots.spool)],
            capture_output=True, text=True, encoding="utf-8", timeout=600)
        return done

    def ops_ok(self, *arguments):
        done = self.ops_cli(*arguments)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def submit(self, *arguments):
        return self.ops_ok(*arguments)

    def answers(self, governor, verb=None):
        conn = governor.store().connection()
        out = []
        for row in conn.execute("SELECT verb, state, answer FROM spool_requests "
                                "ORDER BY rowid"):
            try:
                body = json.loads(row["answer"] or "{}")
            except ValueError:
                body = {}
            if verb is not None and row["verb"] != verb:
                continue
            out.append({"verb": row["verb"], "state": row["state"],
                        "answer": body})
        return out

    def grant_events(self, governor, grant_id, action="decide"):
        conn = governor.store().connection()
        return conn.execute(
            "SELECT state_to, payload, at FROM events WHERE entity_type='grant' "
            "AND entity_id=? AND json_extract(payload, '$.action')=? "
            "ORDER BY seq", (grant_id, action)).fetchall()

    def backup_and_restore(self, prepared):
        """The shipped backup, an anchor after it, and the restore of the copy.

        `prepared(governor)` seeds comments and grants on the governor it is
        handed; this call closes it, takes the backup, posts the anchor that the
        acceptance will name, and restores the backup over the store.
        """
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)
        prepared(governor)
        governor.close()
        try:
            self.conn.close()                    # the fixture's own handle
        except Exception:                        # noqa: BLE001 - already gone
            pass
        self.stale_snapshot()
        taken = self.ops_ok("backup")
        backup = taken["backup"]["path"]
        store = ledger_module.Ledger.open(self.roots.db)
        try:
            tracker = durable_tracker.JsonTracker(
                self.roots.tmp / "tracker.json")
            tracker.author = MINE
            posted = anchor.post(store, tracker, TICKET, author=MINE)
        finally:
            store.close()
        self.assertEqual(posted.state, "confirmed", posted)
        restored = self.ops_ok("restore", "--backup", backup, "--replace",
                               "--drill-id", "d-o33")
        self.assertEqual(restored["drill"]["outcome"], "passed", restored)

    def withheld_anchor(self):
        governor = self.build(plans=False)
        withheld = anchor.post(governor.store(), governor.tracker, TICKET,
                               author=MINE)
        self.assertEqual(withheld.state, "withheld", withheld)
        governor.close()

    def accept(self):
        self.stale_snapshot()
        accepted = self.ops_ok("accept-restore", "--actor", "the-owner",
                               "--reason", "the drill's own act")
        self.assertTrue(accepted["acceptance"], accepted)

    def through_restore(self, grants, seeded=()):
        """Backup, restore, accept-restore: the grants come back held."""
        def prepared(governor):
            for comment_id, body, at in seeded:
                self.comment(governor, body, comment_id=comment_id, at=at)
            for entry in grants:
                grant_id, scope, source = entry[:3]
                expires_at = entry[3] if len(entry) > 3 else None
                self.record_grant(governor, grant_id, scope=scope,
                                  source=source, expires_at=expires_at)
        self.backup_and_restore(prepared)
        self.withheld_anchor()
        self.accept()
        governor = self.build(plans=False)
        for entry in grants:
            self.assertEqual(governor.register().grant(entry[0]).state,
                             "OUTCOME_UNKNOWN",
                             "%s was not held by the acceptance" % (entry[0],))
        return governor

    def decide(self, governor, grant_id, decision, source, reason=REASON,
               ticket=None, actor=None):
        arguments = ["decide-grant", "--grant", grant_id, "--grant-state",
                     decision, "--reason", reason]
        if source:
            arguments += ["--source", source]
        if ticket:
            arguments += ["--ticket", ticket]
        if actor:
            arguments += ["--actor", actor]
        self.submit(*arguments)
        self.tick(governor)
        return self.answers(governor, "decide-grant")[-1]["answer"]


class ClosedByO25(Base):
    """The two Part R attacks the S4-O25 tree already refuses."""

    def test_r1b_the_grants_own_pre_restore_source_is_spent(self):
        """The reader's R-1(b): the source comment replayed after the restore."""
        governor = self.through_restore(
            [(GRANT, TICKET, "jira:comment:701")],
            seeded=[("701", "DECIDE %s active" % GRANT, BEFORE)])
        body = self.decide(governor, GRANT, "active", "jira:comment:701")
        self.assertFalse(body.get("ok"), body)
        self.assertEqual(body.get("code"), "request_invalid", body)
        self.assertEqual(governor.register().grant(GRANT).state,
                         "OUTCOME_UNKNOWN", "a pre-restore line settled it")
        self.assertEqual(self.grant_events(governor, GRANT), [])

    def test_r4a_a_replay_on_a_revoked_grant_is_refused(self):
        """The reader's R-4(a): a replay must not call a revoked grant active."""
        governor = self.through_restore([(GRANT, TICKET, "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        body = self.decide(governor, GRANT, "active", source)
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(governor.register().grant(GRANT).state, "active")
        governor.register().revoke_grant(GRANT, "not wanted",
                                         "jira:comment:900")
        again = self.decide(governor, GRANT, "active", source)
        self.assertFalse(again.get("ok"), again)
        self.assertEqual(again.get("code"), "duplicate_event", again)
        self.assertEqual(governor.register().grant(GRANT).state, "revoked",
                         "a replay withdrew the revocation")


class Revocation(Base):
    """R-1: a revocation too is the owner's later line (the operator asks)."""

    def test_a_revocation_without_the_owners_line_is_refused(self):
        governor = self.through_restore([(GRANT, TICKET, "jira:comment:701")])
        body = self.decide(governor, GRANT, "revoked", None,
                           actor="the-operator")
        self.assertFalse(body.get("ok"), body)
        self.assertIn(body.get("code"), ("argument_missing", "request_invalid"),
                      body)
        self.assertEqual(governor.register().grant(GRANT).state,
                         "OUTCOME_UNKNOWN",
                         "an operator's typed name revoked the grant")
        self.assertEqual(self.grant_events(governor, GRANT), [])

    def test_a_revocation_is_decided_by_the_owners_line_and_names_the_asker(self):
        governor = self.through_restore([(GRANT, TICKET, "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s revoked" % GRANT)
        body = self.decide(governor, GRANT, "revoked", source,
                           actor="the-operator")
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(governor.register().grant(GRANT).state, "revoked")
        events = self.grant_events(governor, GRANT)
        self.assertEqual(len(events), 1, events)
        payload = json.loads(events[0]["payload"])
        self.assertEqual(payload.get("actor"), OWNER, payload)
        self.assertEqual(payload.get("asked_by"), "the-operator", payload)
        self.assertEqual(payload.get("source"), source, payload)

    def test_a_revocation_line_written_before_the_restore_is_refused(self):
        governor = self.through_restore(
            [(GRANT, TICKET, "jira:comment:701")],
            seeded=[("702", "DECIDE %s revoked" % GRANT, BEFORE)])
        body = self.decide(governor, GRANT, "revoked", "jira:comment:702",
                          actor="the-operator")
        self.assertFalse(body.get("ok"), body)
        self.assertEqual(body.get("code"), "request_invalid", body)
        self.assertEqual(governor.register().grant(GRANT).state,
                         "OUTCOME_UNKNOWN", "a pre-restore line revoked it")


class AfterRestore(Base):
    """R-1: only a line written **after the restore** decides."""

    def test_a_pre_restore_owner_line_replayed_after_the_restore_is_refused(self):
        """Not the grant's source: a later comment id, still before the backup."""
        governor = self.through_restore(
            [(GRANT, TICKET, "jira:comment:701")],
            seeded=[("702", "DECIDE %s active" % GRANT, BEFORE)])
        body = self.decide(governor, GRANT, "active", "jira:comment:702")
        self.assertFalse(body.get("ok"), body)
        self.assertEqual(body.get("code"), "request_invalid", body)
        self.assertEqual(governor.register().grant(GRANT).state,
                         "OUTCOME_UNKNOWN",
                         "a line from before the backup settled the grant")
        self.assertEqual(self.grant_events(governor, GRANT), [])

    def test_a_line_written_after_the_restore_settles_it(self):
        governor = self.through_restore([(GRANT, TICKET, "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        body = self.decide(governor, GRANT, "active", source)
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(governor.register().grant(GRANT).state, "active")


class ScopeTicket(Base):
    """R-2: the ticket comes from the request, through the one scope reader."""

    def test_a_done_grant_is_settled_on_its_tickets_own_thread(self):
        scope = "done:%s:%s:%d" % (TICKET, "abcdef123456", 1)
        governor = self.through_restore([(GRANT, scope, "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        body = self.decide(governor, GRANT, "active", source, ticket=TICKET)
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(governor.register().grant(GRANT).state, "active")

    def test_a_ticket_prefix_grant_is_settled_on_its_tickets_own_thread(self):
        governor = self.through_restore(
            [(GRANT2, "ticket:" + TICKET, "jira:comment:702")])
        source = self.comment(governor, "DECIDE %s active" % GRANT2)
        body = self.decide(governor, GRANT2, "active", source, ticket=TICKET)
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(governor.register().grant(GRANT2).state, "active")

    def test_a_merge_scope_is_not_settled_from_the_tracker(self):
        scope = "merge:%s#1@%s" % ("org/name", "a" * 40)
        governor = self.through_restore([(GRANT, scope, "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        body = self.decide(governor, GRANT, "active", source, ticket=TICKET)
        self.assertFalse(body.get("ok"), body)
        self.assertEqual(body.get("code"), "request_invalid", body)
        self.assertEqual(governor.register().grant(GRANT).state,
                         "OUTCOME_UNKNOWN",
                         "a merge grant was settled from the tracker")

    def test_a_request_ticket_the_grant_does_not_name_is_refused(self):
        scope = "done:%s:%s:%d" % (TICKET, "abcdef123456", 1)
        governor = self.through_restore([(GRANT, scope, "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s active" % GRANT,
                              ticket="PROJ-3")
        body = self.decide(governor, GRANT, "active", source, ticket="PROJ-3")
        self.assertFalse(body.get("ok"), body)
        self.assertEqual(body.get("code"), "request_invalid", body)
        self.assertEqual(governor.register().grant(GRANT).state,
                         "OUTCOME_UNKNOWN", "another ticket settled it")


class QueuedAct(Base):
    """R-3: a queued act is plain JSON in the spool report, and runs once."""

    def prepare(self, governor):
        self.comment(governor, "DECIDE %s active" % GRANT, "1701")
        self.record_grant(governor, GRANT, TICKET, "jira:comment:701")
        governor.register().record_definitional(ifc.DefinitionalRuling(
            RULING, "what does the merge date mean", "the owner's words, verbatim",
            ("the 12-06 merge", "another day"), CONDITION, "OPEN", None,
            "scripts/measure_example.py", "0" * 64, "0" * 40))
        conn = governor.store().connection()
        measurement_id = "M-%s-1" % RULING
        conn.execute(
            "INSERT INTO measurements(id, definitional_id, attempt_no, "
            "script_path, script_sha256, script_commit, run_by, started_at, "
            "ended_at, results, discriminating) VALUES(?, ?, 1, ?, ?, ?, "
            "'runner', ?, ?, ?, 1)",
            (measurement_id, RULING, "scripts/measure_example.py", "0" * 64,
             "0" * 40, "2026-12-30T00:00:00", "2026-12-30T00:01:00",
             json.dumps({"the 12-06 merge": 1, "another day": 2},
                        sort_keys=True)))
        governor.store().append(conn, ifc.Event(
            event_id="measurement:%s:create:1" % measurement_id,
            kind="measurement", entity_type="measurement",
            entity_id=measurement_id, at="2026-12-30T00:01:00",
            payload={"origin": "runner", "definitional_id": RULING,
                     "attempt_no": 1, "script_path": "scripts/measure_example.py",
                     "script_sha256": "0" * 64, "script_commit": "0" * 40,
                     "inputs_sha256": "i",
                     "results": {"the 12-06 merge": "1", "another day": "2"}}), 0)
        conn.commit()
        self.comment(governor, "MET %s: %s" % (RULING, EVIDENCE), "1702")

    def test_a_queued_act_does_not_kill_the_tick_and_runs_once_after_acceptance(self):
        self.backup_and_restore(self.prepare)
        self.withheld_anchor()
        governor = self.build(plans=False)      # the store: unaccepted restore
        self.ops_ok("decide-grant", "--grant", GRANT, "--grant-state", "active",
                    "--source", "jira:comment:1701", "--reason", REASON,
                    "--ticket", TICKET)
        self.ops_ok("condition-met", "--ruling", RULING, "--source",
                    "jira:comment:1702", "--evidence", EVIDENCE,
                    "--ticket", TICKET)
        report = self.tick(governor)            # R-3: this tick must not die
        held = report.spool.get("held") or []
        self.assertEqual(len(held), 2, held)
        self.assertEqual([list(one) for one in held], held,
                         "the spool's held rows are not plain JSON: %r" % (held,))
        self.assertEqual(self.grant_events(governor, GRANT), [],
                         "an unaccepted restore applied an act")
        governor.close()
        self.accept()
        governor = self.build(plans=False)
        self.tick(governor)
        self.assertEqual(governor.register().grant(GRANT).state, "active",
                         self.answers(governor, "decide-grant"))
        self.assertEqual(len(self.grant_events(governor, GRANT)), 1)
        row = governor.store().connection().execute(
            "SELECT condition_evidence FROM definitional_rulings WHERE id=?",
            (RULING,)).fetchone()
        self.assertEqual(row["condition_evidence"], EVIDENCE)
        self.tick(governor)                      # nothing twice on a second tick
        self.assertEqual(len(self.grant_events(governor, GRANT)), 1)
        events = governor.store().connection().execute(
            "SELECT COUNT(*) FROM events WHERE entity_type='definitional' AND "
            "entity_id=? AND json_extract(payload, '$.evidence') IS NOT NULL",
            (RULING,)).fetchone()[0]
        self.assertEqual(events, 1, "the second tick met the condition twice")


class ReplayClosed(Base):
    """R-4(b): a closed ruling refuses the same evidence."""

    def setUp(self):
        super().setUp()
        self.gov = self.build()
        self.own_page(self.gov)
        self.tick(self.gov)
        self.gov.register().record_definitional(ifc.DefinitionalRuling(
            RULING, "what does the merge date mean", "the owner's words, verbatim",
            ("the 12-06 merge", "another day"), CONDITION, "OPEN", None,
            "scripts/measure_example.py", "0" * 64, "0" * 40))
        conn = self.gov.store().connection()
        measurement_id = "M-%s-1" % RULING
        conn.execute(
            "INSERT INTO measurements(id, definitional_id, attempt_no, "
            "script_path, script_sha256, script_commit, run_by, started_at, "
            "ended_at, results, discriminating) VALUES(?, ?, 1, ?, ?, ?, "
            "'runner', ?, ?, ?, 1)",
            (measurement_id, RULING, "scripts/measure_example.py", "0" * 64,
             "0" * 40, "2026-12-30T00:00:00", "2026-12-30T00:01:00",
             json.dumps({"the 12-06 merge": 1, "another day": 2},
                        sort_keys=True)))
        self.gov.store().append(conn, ifc.Event(
            event_id="measurement:%s:create:1" % measurement_id,
            kind="measurement", entity_type="measurement",
            entity_id=measurement_id, at="2026-12-30T00:01:00",
            payload={"origin": "runner", "definitional_id": RULING,
                     "attempt_no": 1, "script_path": "scripts/measure_example.py",
                     "script_sha256": "0" * 64, "script_commit": "0" * 40,
                     "inputs_sha256": "i",
                     "results": {"the 12-06 merge": "1", "another day": "2"}}), 0)
        conn.commit()

    def condition(self):
        return self.gov.store().connection().execute(
            "SELECT condition_met_at, condition_evidence, condition_state "
            "FROM definitional_rulings WHERE id=?", (RULING,)).fetchone()

    def condition_events(self):
        return self.gov.store().connection().execute(
            "SELECT payload, at FROM events WHERE entity_type='definitional' "
            "AND entity_id=? AND json_extract(payload, '$.evidence') IS NOT NULL "
            "ORDER BY seq", (RULING,)).fetchall()

    def test_a_closed_ruling_refuses_the_same_evidence(self):
        source = self.comment(self.gov, "MET %s: %s" % (RULING, EVIDENCE),
                              "1801")
        self.submit("condition-met", "--ruling", RULING, "--source", source,
                    "--evidence", EVIDENCE, "--ticket", TICKET)
        self.tick(self.gov)
        self.assertTrue(self.condition()["condition_met_at"])
        closed = self.gov.register().decide_definitional(
            RULING, "the 12-06 merge", source)
        self.assertEqual(closed.condition_state, "CLOSED")
        before = len(self.condition_events())
        self.submit("condition-met", "--ruling", RULING, "--source", source,
                    "--evidence", EVIDENCE, "--ticket", TICKET)
        self.tick(self.gov)
        answer = self.answers(self.gov, "condition-met")[-1]["answer"]
        self.assertFalse(answer.get("ok"), answer)
        self.assertEqual(answer.get("code"), "adjudication_open", answer)
        self.assertEqual(len(self.condition_events()), before,
                         "a closed ruling recorded its condition again")

    def test_an_open_rulings_replay_still_answers(self):
        source = self.comment(self.gov, "MET %s: %s" % (RULING, EVIDENCE),
                              "1802")
        self.submit("condition-met", "--ruling", RULING, "--source", source,
                    "--evidence", EVIDENCE, "--ticket", TICKET)
        self.tick(self.gov)
        self.submit("condition-met", "--ruling", RULING, "--source", source,
                    "--evidence", EVIDENCE, "--ticket", TICKET)
        self.tick(self.gov)                      # the same act, answered again
        answer = self.answers(self.gov, "condition-met")[-1]["answer"]
        self.assertTrue(answer.get("ok"), answer)
        self.assertTrue((answer.get("payload") or {}).get("replay"), answer)


class Provenance(Base):
    """R-5(a): the event names the comment and the tick's own time."""

    def test_the_decide_event_names_the_comment_and_the_ticks_time(self):
        governor = self.through_restore([(GRANT, TICKET, "jira:comment:701")])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        governor._clock.set(CLOCK)
        body = self.decide(governor, GRANT, "active", source)
        self.assertTrue(body.get("ok"), body)
        events = self.grant_events(governor, GRANT)
        self.assertEqual(len(events), 1, events)
        payload = json.loads(events[0]["payload"])
        self.assertEqual(payload.get("source"), source, payload)
        self.assertEqual(payload.get("at"), "2028-06-01T00:00:00", payload)
        self.assertEqual(events[0]["at"], "2028-06-01T00:00:00", events[0])

    def test_the_condition_event_names_the_comment_and_the_owner(self):
        self.gov = self.build()
        self.own_page(self.gov)
        self.tick(self.gov)
        self.gov.register().record_definitional(ifc.DefinitionalRuling(
            RULING, "what does the merge date mean", "the owner's words, verbatim",
            ("the 12-06 merge", "another day"), CONDITION, "OPEN", None,
            "scripts/measure_example.py", "0" * 64, "0" * 40))
        source = self.comment(self.gov, "MET %s: %s" % (RULING, EVIDENCE),
                              "1901")
        self.gov._clock.set(CLOCK)
        self.submit("condition-met", "--ruling", RULING, "--source", source,
                    "--evidence", EVIDENCE, "--ticket", TICKET)
        self.tick(self.gov)
        events = self.gov.store().connection().execute(
            "SELECT payload FROM events WHERE entity_type='definitional' AND "
            "entity_id=? AND json_extract(payload, '$.evidence') IS NOT NULL",
            (RULING,)).fetchall()
        self.assertEqual(len(events), 1, events)
        payload = json.loads(events[0]["payload"])
        self.assertEqual(payload.get("source"), source, payload)
        self.assertEqual(payload.get("actor"), OWNER, payload)


class Limits(Base):
    """R-5(b), R-5(c): an expired grant is not revived; one live grant a scope."""

    def test_an_expired_grant_is_not_revived(self):
        governor = self.through_restore(
            [(GRANT, TICKET, "jira:comment:701", "2020-01-01T00:00:00")])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        body = self.decide(governor, GRANT, "active", source)
        self.assertFalse(body.get("ok"), body)
        self.assertEqual(body.get("code"), "grant_expired", body)
        self.assertEqual(governor.register().grant(GRANT).state,
                         "OUTCOME_UNKNOWN", "an expired grant came back")

    def test_a_second_active_grant_on_the_scope_is_refused(self):
        governor = self.through_restore([
            (GRANT, TICKET, "jira:comment:701"),
            (GRANT2, TICKET, "jira:comment:702")])
        source2 = self.comment(governor, "DECIDE %s active" % GRANT2)
        first = self.decide(governor, GRANT2, "active", source2)
        self.assertTrue(first.get("ok"), first)
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        second = self.decide(governor, GRANT, "active", source)
        self.assertFalse(second.get("ok"), second)
        self.assertEqual(second.get("code"), "request_invalid", second)
        live = governor.store().connection().execute(
            "SELECT id FROM grants WHERE scope=? AND state='active'",
            (TICKET,)).fetchall()
        self.assertEqual([row["id"] for row in live], [GRANT2], live)


if __name__ == "__main__":
    unittest.main()
