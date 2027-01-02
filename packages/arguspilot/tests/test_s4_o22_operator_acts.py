#!/usr/bin/env python3
"""S4-O22 — the two operator acts that had no command (AUT-2, AUT-7).

(1) After a restore every live grant stands at OUTCOME_UNKNOWN and the register
texts tell the operator to call `decide_grant`; this file runs the shipped
`ops.py decide-grant` through backup, restore, accept-restore, the act and the
next real `Governor.tick()`: the owner's own comment (read on the tracker at the
moment of the act, `owner_channel.owner_source`) is the only thing that sets a
grant back to active; the operator may ask for a revocation; a crash inside the
act leaves nothing twice and nothing withdrawn; an unreadable thread holds the
grant and is named.

(2) A definitional ruling with an open condition could not be closed: the
shipped `ops.py condition-met` records the condition met with its evidence named
in the owner's comment, and the ruling can then be decided; a source that names
no ruling, is not the owner, or a crash inside the act leaves it OPEN.

Run: python -m unittest test_s4_o22_operator_acts -v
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
import anchor  # noqa: E402
import durable_tracker  # noqa: E402
import grant_register  # noqa: E402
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
RULING = "DD-O22-1"
CONDITION = "when the 12-06 merge lands"
EVIDENCE = "the 12-06 merge landed"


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
                ticket=TICKET):
        """One comment on the named ticket, kept in the file tracker."""
        if comment_id is None:
            self._comment_number = getattr(self, "_comment_number", 2000) + 1
            comment_id = str(self._comment_number)
        tracker = governor._raw_tracker
        tracker.comments.setdefault(ticket, []).append(
            ifc.Comment(str(comment_id), author, self.after_now(),
                        body=body, key=ticket))
        save = getattr(tracker, "_save", None)
        if save is not None:
            save()
        return "jira:comment:%s" % (comment_id,)

    @staticmethod
    def after_now():
        """A comment time after the rows the test wrote: the act is later."""
        from datetime import datetime, timedelta, timezone
        return (datetime.now(timezone.utc).replace(microsecond=0)
                + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")

    def record_grant(self, governor, grant_id, scope=TICKET, source=None):
        return governor.register().record_grant(ifc.Grant(
            grant_id, scope, "active", source or ("jira:comment:7%s"
                                                  % grant_id[-1:]),
            "owner_comment"))

    def grant_row(self, governor, grant_id):
        return governor.store().connection().execute(
            "SELECT id, scope, state FROM grants WHERE id=?",
            (grant_id,)).fetchone()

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
            "SELECT state_to, payload FROM events WHERE entity_type='grant' "
            "AND entity_id=? AND json_extract(payload, '$.action')=? "
            "ORDER BY seq", (grant_id, action)).fetchall()

    def value(self, governor, sql, args=()):
        return governor.store().connection().execute(sql, args).fetchone()

    def through_restore(self, grants):
        """Backup, an anchor after it, restore, accept-restore: a held grant.

        `grants` is [(grant_id, scope, source)]. The three commands are the
        shipped `ops.py` verbs; the anchor is the governor's own post (the
        tick's stage cannot be due twice a day, and the accept names a withheld
        post the store itself recorded).
        """
        governor = self.build()
        self.own_page(governor)
        self.tick(governor)
        for grant_id, scope, source in grants:
            self.record_grant(governor, grant_id, scope=scope, source=source)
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
                               "--drill-id", "d-o22")
        self.assertEqual(restored["drill"]["outcome"], "passed", restored)

        governor = self.build(plans=False)
        withheld = anchor.post(governor.store(), governor.tracker, TICKET,
                               author=MINE)
        self.assertEqual(withheld.state, "withheld", withheld)
        governor.close()

        self.stale_snapshot()
        accepted = self.ops_ok("accept-restore", "--actor", "the-owner",
                               "--reason", "the drill's own act")
        self.assertTrue(accepted["acceptance"], accepted)
        governor = self.build(plans=False)
        for grant_id, _scope, _source in grants:
            self.assertEqual(governor.register().grant(grant_id).state,
                             "OUTCOME_UNKNOWN",
                             "%s was not held by the acceptance" % (grant_id,))
        return governor


class DecideGrant(Base):
    def test_the_command_refuses_empty_arguments(self):
        for verb in ("decide-grant", "condition-met"):
            done = self.ops_cli(verb)
            self.assertNotEqual(done.returncode, 0, (verb, done.stdout))
            body = json.loads(done.stdout)
            self.assertFalse(body.get("ok"), body)
            self.assertEqual(body.get("code"), "argument_missing", body)

    def test_the_owner_sets_a_held_grant_back_to_active_and_the_tick_uses_it(self):
        governor = self.through_restore([(GRANT, TICKET, "jira:comment:701")])
        self.assertEqual(self.grant_events(governor, GRANT), [],
                         "a decide event already exists before the act")
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        self.submit("decide-grant", "--grant", GRANT, "--grant-state", "active",
                    "--source", source, "--reason", REASON, "--ticket", TICKET)
        self.tick(governor)

        answers = self.answers(governor, "decide-grant")
        self.assertEqual(len(answers), 1, answers)
        self.assertTrue(answers[0]["answer"].get("ok"), answers[0])
        payload = answers[0]["answer"].get("payload") or {}
        self.assertEqual(payload.get("state"), "active", payload)
        self.assertEqual(governor.register().grant(GRANT).state, "active")
        self.assertEqual(governor.register().require_grant(TICKET).grant_id,
                         GRANT, "the tick cannot use the grant it settled")
        events = self.grant_events(governor, GRANT)
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["state_to"], "active", events)
        self.assertEqual(json.loads(events[0]["payload"])["actor"], OWNER)

        self.tick(governor)                      # nothing twice on the next tick
        self.assertEqual(len(self.grant_events(governor, GRANT)), 1,
                         "a second tick wrote a second decide event")

    def test_a_source_that_is_not_the_owner_or_names_no_grant_holds_the_grant(self):
        governor = self.through_restore([(GRANT, TICKET, 'jira:comment:701')])
        cases = [
            ("jira:comment:999999999", None, "key_lookup_missing"),
            (None, ("%s: settle it" % GRANT, MINE), "transcript_is_not_an_approval"),
            (None, ("a word about something else", OWNER), "request_invalid"),
        ]
        for number, (fabricated, made, code) in enumerate(cases, 1):
            if made is not None:
                body, author = made
                source = self.comment(governor, body, "110%d" % number,
                                      author=author)
            else:
                source = fabricated
            self.submit("decide-grant", "--grant", GRANT, "--grant-state",
                        "active", "--source", source, "--reason", REASON)
            self.tick(governor)
            answers = self.answers(governor, "decide-grant")
            self.assertEqual(answers[-1]["answer"].get("code"), code,
                             answers[-1])
            self.assertEqual(governor.register().grant(GRANT).state,
                             "OUTCOME_UNKNOWN",
                             "%r took the grant out of the restore's hold"
                             % (source,))
            self.assertEqual(self.grant_events(governor, GRANT), [])

        source = self.comment(governor, "DECIDE %s active" % GRANT, "1104")
        self.submit("decide-grant", "--grant", GRANT, "--grant-state", "active",
                    "--source", source, "--reason", REASON)
        self.tick(governor)
        self.assertEqual(governor.register().grant(GRANT).state, "active")

    def test_an_unreadable_thread_holds_the_grant_and_names_it(self):
        scope = "PROJ-3"                        # no hold page reads this ticket
        governor = self.through_restore([(GRANT2, scope, "jira:comment:702")])
        tracker = governor._raw_tracker
        readable = tracker.read_comments

        def unreadable(key):
            if key == scope:
                raise RuntimeError("the tracker is down")
            return readable(key)

        tracker.read_comments = unreadable
        try:
            self.submit("decide-grant", "--grant", GRANT2, "--grant-state",
                        "active", "--source", "jira:comment:703",
                        "--reason", REASON)
            self.tick(governor)
        finally:
            tracker.read_comments = readable
        answers = self.answers(governor, "decide-grant")
        self.assertEqual(answers[-1]["answer"].get("code"), "adapter_unknown",
                         answers[-1])
        self.assertIn(scope, answers[-1]["answer"].get("payload", {}).get(
            "detail", ""), answers[-1])
        self.assertEqual(governor.register().grant(GRANT2).state,
                         "OUTCOME_UNKNOWN", "an unreadable thread took it out")
        self.assertEqual(self.grant_events(governor, GRANT2), [])

        source = self.comment(governor, "DECIDE %s active" % GRANT2, "1501",
                              ticket=scope)
        self.submit("decide-grant", "--grant", GRANT2, "--grant-state", "active",
                    "--source", source, "--reason", REASON)
        self.tick(governor)
        self.assertEqual(governor.register().grant(GRANT2).state, "active")

    def test_a_crash_inside_the_act_leaves_nothing_twice_and_the_second_tick_does_the_act_once(self):
        governor = self.through_restore([(GRANT, TICKET, 'jira:comment:701')])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        original = grant_register.AuthorityRegister.decide_grant

        def killed(this, *arguments, **options):
            answer = original(this, *arguments, **options)
            raise KeyboardInterrupt("killed inside the act")

        grant_register.AuthorityRegister.decide_grant = killed
        try:
            self.submit("decide-grant", "--grant", GRANT, "--grant-state",
                        "active", "--source", source, "--reason", REASON)
            with self.assertRaises(KeyboardInterrupt):
                self.tick(governor)
        finally:
            grant_register.AuthorityRegister.decide_grant = original
        self.assertEqual(governor.register().grant(GRANT).state,
                         "OUTCOME_UNKNOWN", "the crash left the act behind")
        self.assertEqual(self.grant_events(governor, GRANT), [],
                         "the crash left a decide event behind")

        self.tick(governor)                      # the request is still queued
        self.assertEqual(governor.register().grant(GRANT).state, "active")
        self.assertEqual(len(self.grant_events(governor, GRANT)), 1,
                         "the second tick did the act twice")
        answers = self.answers(governor, "decide-grant")
        self.assertEqual(len(answers), 1, answers)
        self.assertTrue(answers[0]["answer"].get("ok"), answers[0])

    def test_an_act_whose_answer_was_lost_answers_success_and_does_not_withdraw_it(self):
        governor = self.through_restore([(GRANT, TICKET, 'jira:comment:701')])
        source = self.comment(governor, "DECIDE %s active" % GRANT)
        governor.register().decide_grant(GRANT, "active", OWNER, REASON)
        self.submit("decide-grant", "--grant", GRANT, "--grant-state", "active",
                    "--source", source, "--reason", REASON)
        self.tick(governor)
        answers = self.answers(governor, "decide-grant")
        self.assertEqual(len(answers), 1, answers)
        self.assertTrue(answers[0]["answer"].get("ok"), answers[0])
        payload = answers[0]["answer"].get("payload") or {}
        self.assertTrue(payload.get("replay"), payload)
        self.assertEqual(governor.register().grant(GRANT).state, "active",
                         "the replay withdrew the act")
        self.assertEqual(len(self.grant_events(governor, GRANT)), 1,
                         "the replay wrote a second decide event")

    def test_the_operator_may_ask_for_a_revocation(self):
        governor = self.through_restore([(GRANT, TICKET, 'jira:comment:701')])
        source = self.comment(governor, "DECIDE %s revoked" % GRANT)
        self.submit("decide-grant", "--grant", GRANT, "--grant-state", "revoked",
                    "--source", source, "--actor", "the-operator",
                    "--reason", REVOKE)
        self.tick(governor)
        answers = self.answers(governor, "decide-grant")
        self.assertTrue(answers[-1]["answer"].get("ok"), answers[-1])
        self.assertEqual(governor.register().grant(GRANT).state, "revoked")
        events = self.grant_events(governor, GRANT)
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["state_to"], "revoked", events)


class ConditionMet(Base):
    def setUp(self):
        super().setUp()
        self.gov = self.build()
        self.own_page(self.gov)
        self.tick(self.gov)
        self.register_condition()

    def register_condition(self):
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
                     "attempt_no": 1,
                     "script_path": "scripts/measure_example.py",
                     "script_sha256": "0" * 64, "script_commit": "0" * 40,
                     "inputs_sha256": "i",
                     "results": {"the 12-06 merge": "1", "another day": "2"}}), 0)
        conn.commit()

    def ruling(self):
        return self.gov.store().connection().execute(
            "SELECT * FROM definitional_rulings WHERE id=?",
            (RULING,)).fetchone()

    def condition_events(self):
        conn = self.gov.store().connection()
        return conn.execute(
            "SELECT payload FROM events WHERE entity_type='definitional' AND "
            "entity_id=? AND json_extract(payload, '$.evidence') IS NOT NULL "
            "ORDER BY seq", (RULING,)).fetchall()

    def test_the_owner_names_the_evidence_and_the_ruling_can_close(self):
        with self.assertRaises(ifc.InterfaceRefused) as seen:
            self.gov.register().decide_definitional(
                RULING, "the 12-06 merge", "jira:comment:900")
        self.assertEqual(seen.exception.code, ifc.ADJUDICATION_OPEN)
        self.assertIn("condition", str(seen.exception))

        source = self.comment(self.gov, "MET %s: %s"
                              % (RULING, EVIDENCE), "1201")
        self.submit("condition-met", "--ruling", RULING, "--source", source,
                    "--evidence", EVIDENCE, "--ticket", TICKET)
        self.tick(self.gov)
        answers = self.answers(self.gov, "condition-met")
        self.assertEqual(len(answers), 1, answers)
        self.assertTrue(answers[0]["answer"].get("ok"), answers[0])
        body = self.ruling()
        self.assertEqual(body["condition_evidence"], EVIDENCE)
        self.assertTrue(body["condition_met_at"], body)
        self.assertEqual(len(self.condition_events()), 1,
                         "the condition was recorded without its event")
        closed = self.gov.register().decide_definitional(
            RULING, "the 12-06 merge", "jira:comment:1201")
        self.assertEqual(closed.condition_state, "CLOSED")
        self.assertEqual(closed.chosen_candidate, "the 12-06 merge")

    def test_a_source_that_names_no_ruling_or_is_not_the_owner_holds_it(self):
        cases = [
            ("jira:comment:999999999", None, "key_lookup_missing"),
            (None, ("the condition is met: %s" % EVIDENCE, MINE),
             "transcript_is_not_an_approval"),
            (None, ("a word about something else", OWNER), "request_invalid"),
        ]
        for number, (fabricated, made, code) in enumerate(cases, 1):
            if made is not None:
                body, author = made
                source = self.comment(self.gov, body, "130%d" % number,
                                      author=author)
            else:
                source = fabricated
            self.submit("condition-met", "--ruling", RULING, "--source",
                        source, "--evidence", EVIDENCE, "--ticket", TICKET)
            self.tick(self.gov)
            answers = self.answers(self.gov, "condition-met")
            self.assertEqual(answers[-1]["answer"].get("code"), code,
                             answers[-1])
            self.assertFalse(self.ruling()["condition_met_at"],
                             "%r met the condition" % (source,))

        source = self.comment(self.gov, "MET %s: %s"
                              % (RULING, EVIDENCE), "1304")
        self.submit("condition-met", "--ruling", RULING, "--source", source,
                    "--evidence", EVIDENCE, "--ticket", TICKET)
        self.tick(self.gov)
        self.assertEqual(self.ruling()["condition_evidence"], EVIDENCE)

    def test_an_unreadable_thread_holds_the_ruling_open_and_names_it(self):
        tracker = self.gov._raw_tracker
        readable = tracker.read_comments

        def unreadable(key):
            if key == "PROJ-3":
                raise RuntimeError("the tracker is down")
            return readable(key)

        tracker.read_comments = unreadable
        try:
            self.submit("condition-met", "--ruling", RULING, "--source",
                        "jira:comment:1601", "--evidence", EVIDENCE,
                        "--ticket", "PROJ-3")
            self.tick(self.gov)
        finally:
            tracker.read_comments = readable
        answers = self.answers(self.gov, "condition-met")
        self.assertEqual(answers[-1]["answer"].get("code"), "adapter_unknown",
                         answers[-1])
        self.assertIn("PROJ-3", answers[-1]["answer"].get("payload", {}).get(
            "detail", ""), answers[-1])
        self.assertFalse(self.ruling()["condition_met_at"],
                         "an unreadable thread met the condition")

        source = self.comment(self.gov, "MET %s: %s"
                              % (RULING, EVIDENCE), "1602", ticket="PROJ-3")
        self.submit("condition-met", "--ruling", RULING, "--source", source,
                    "--evidence", EVIDENCE, "--ticket", "PROJ-3")
        self.tick(self.gov)
        self.assertEqual(self.ruling()["condition_evidence"], EVIDENCE)

    def test_a_crash_inside_the_act_leaves_the_ruling_open_and_the_second_tick_records_once(self):
        import definitional
        source = self.comment(self.gov, "MET %s: %s"
                              % (RULING, EVIDENCE), "1401")
        original = definitional.Definitional.record_condition_met

        def killed(this, *arguments, **options):
            answer = original(this, *arguments, **options)
            raise KeyboardInterrupt("killed inside the act")

        definitional.Definitional.record_condition_met = killed
        try:
            self.submit("condition-met", "--ruling", RULING, "--source",
                        source, "--evidence", EVIDENCE, "--ticket", TICKET)
            with self.assertRaises(KeyboardInterrupt):
                self.tick(self.gov)
        finally:
            definitional.Definitional.record_condition_met = original
        self.assertFalse(self.ruling()["condition_met_at"],
                         "the crash left the condition met")
        self.assertEqual(self.condition_events(), [])

        self.tick(self.gov)
        self.assertEqual(self.ruling()["condition_evidence"], EVIDENCE)
        self.assertEqual(len(self.condition_events()), 1,
                         "the second tick recorded the condition twice")


if __name__ == "__main__":
    unittest.main()
