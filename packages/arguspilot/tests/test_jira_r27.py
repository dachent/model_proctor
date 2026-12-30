#!/usr/bin/env python3
"""r27: the platform's own body is the hash, and the newest move is the proof.

Two rules of the Jira port, each through what ships:

  * a comment's read-back hash comes from the **platform's** body with this
    adapter's `comment: <ticket>` marker taken off (`comment_text`, the inverse
    of `comment_body`) -- so a comment cut or changed on the platform is not this
    write, and a restarted process reads the same answer (no memory);
  * `moved_by_us` names the ticket's **newest** status change: ours, from the
    state it stood on, to the state meant, not older than the attempt -- an old
    move of ours that was reopened and then closed by somebody else is not ours.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_jira_r27.py" -v
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import _support  # noqa: E402

_support.import_package()
sys.path.insert(0, str(_HERE.parents[2] / "core"))

import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import jira_double  # noqa: E402
import selftest_gate  # noqa: E402
import remote_writes  # noqa: E402

TICKET = "PROJ-1"
BODY = "a page about PROJ-7, written on the page ticket"
KEY = "bvh:r27:1"


class Base(unittest.TestCase):
    def setUp(self):
        saved = os.environ.get(selftest_gate.ENV)
        os.environ[selftest_gate.ENV] = jira_adapter.selftest_token()
        self.addCleanup(self._restore, saved)

    @staticmethod
    def _restore(saved):
        if saved is None:
            os.environ.pop(selftest_gate.ENV, None)
        else:
            os.environ[selftest_gate.ENV] = saved

    def adapter(self, double=None):
        double = double or jira_double.JiraHttpDouble(
            jira_double.suite_world(), site="acme.atlassian.net")
        return jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"]), double


class ThePlatformsBody(Base):
    """r27 (2): the hash is read off the platform, never out of this process."""

    def test_a_written_comment_hashes_the_bytes_the_writer_hashed(self):
        adapter, _double = self.adapter()
        adapter.comment(TICKET, BODY, KEY)
        found = adapter.lookup_by_key(KEY)
        self.assertEqual(found.body_hash,
                         remote_writes.body_hash(
                             remote_writes.body_with_key(BODY, KEY)))

    def test_a_restarted_adapter_reads_the_same_hash(self):
        first, double = self.adapter()
        first.comment(TICKET, BODY, KEY)
        # a new process: no memory of the write, only the platform
        second, _same = self.adapter(double)
        found = second.lookup_on(TICKET, KEY)
        self.assertEqual(found.body_hash,
                         remote_writes.body_hash(
                             remote_writes.body_with_key(BODY, KEY)))

    def test_a_comment_changed_on_the_platform_is_not_this_write(self):
        adapter, double = self.adapter()
        adapter.comment(TICKET, BODY, KEY)
        rows = [one for one in double._comment_rows.get(TICKET) or []
                if KEY in jira_double.text_of(one["body"])]
        self.assertEqual(len(rows), 1, rows)
        changed = (jira_adapter.comment_body(TICKET, BODY + " and one word more")
                   + "\n" + KEY)
        rows[0]["body"] = jira_double.adf(changed)
        restarted, _same = self.adapter(double)
        found = restarted.lookup_on(TICKET, KEY)
        self.assertNotEqual(
            found.body_hash,
            remote_writes.body_hash(remote_writes.body_with_key(BODY, KEY)),
            "a changed comment counted as the write")

    def test_a_note_passed_whole_keeps_its_own_bytes(self):
        """A caller that passes a ready note hashes that note, marker and all."""
        adapter, _double = self.adapter()
        note = jira_adapter.comment_note(TICKET, BODY)
        adapter.comment(TICKET, note, KEY)
        found = adapter.lookup_by_key(KEY)
        self.assertEqual(found.body_hash,
                         remote_writes.body_hash(
                             remote_writes.body_with_key(note, KEY)))


class TheNewestMove(Base):
    """r27 (3): the history must show THIS move, and no older one will do."""

    BOT = "harness-bot"

    def adapter_with(self, history):
        scene = {"bot": self.BOT,
                 "tickets": {"PROJ-7": {"state": "Done", "history": history}}}
        return jira_adapter.JiraTrackerAdapter(
            transport=jira_adapter.SceneTransport(scene),
            states={"DONE": "Done"}, done_statuses=["Done"])

    @staticmethod
    def row(frm, to, by, at):
        return {"field": "status", "from": frm, "to": to, "by": by, "at_ms": at}

    def test_the_newest_move_by_us_is_the_attempt_s(self):
        adapter = self.adapter_with([
            self.row("In Progress", "Done", self.BOT,
                     "2026-12-28T09:58:00.000+0000")])
        self.assertTrue(adapter.moved_by_us("PROJ-7", "DONE", "In Progress",
                                            "2026-12-28T09:55:00Z"))

    def test_an_older_move_of_ours_is_not_ours(self):
        """Ours at 08:00, reopened, then Done by a person at 10:00."""
        adapter = self.adapter_with([
            self.row("In Progress", "Done", self.BOT,
                     "2026-12-28T08:00:00.000+0000"),
            self.row("Done", "In Progress", "a-person",
                     "2026-12-28T09:00:00.000+0000"),
            self.row("In Progress", "Done", "a-person",
                     "2026-12-28T10:00:00.000+0000")])
        self.assertFalse(adapter.moved_by_us("PROJ-7", "DONE", "In Progress",
                                             "2026-12-28T09:55:00Z"))

    def test_a_move_older_than_the_attempt_is_not_ours(self):
        adapter = self.adapter_with([
            self.row("In Progress", "Done", self.BOT,
                     "2026-12-28T08:00:00.000+0000")])
        self.assertFalse(adapter.moved_by_us("PROJ-7", "DONE", "In Progress",
                                             "2026-12-28T09:55:00Z"))

    def test_a_move_from_another_state_is_not_ours(self):
        adapter = self.adapter_with([
            self.row("To Do", "Done", self.BOT,
                     "2026-12-28T09:58:00.000+0000")])
        self.assertFalse(adapter.moved_by_us("PROJ-7", "DONE", "In Progress",
                                             "2026-12-28T09:55:00Z"))


if __name__ == "__main__":
    unittest.main()


class AgainAfterAReopen(Base):
    """r28: a ticket we closed and a person reopened is closed again."""

    def test_the_second_close_makes_the_move_once_more(self):
        world = jira_double.condition_world()
        world["tickets"]["PROJ-7"] = {"status": "In Progress"}
        double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        # our earlier close, then a person's reopen: the history holds both
        double._history_rows["PROJ-7"] = [
            {"field": "status", "from": "In Progress", "to": "Done",
             "by": "harness-bot"},
            {"field": "status", "from": "Done", "to": "In Progress",
             "by": "agent"}]
        adapter, _same = self.adapter(double)
        adapter.transition("PROJ-7", "DONE", "jira:comment:1000",
                           "bvh:r28:again")
        self.assertEqual(
            double.issues["PROJ-7"]["fields"]["status"]["name"], "Done",
            "the move was skipped because of an old close of ours")
        ours = [one for one in double._history_rows["PROJ-7"]
                if one.get("by") == "harness-bot" and one.get("to") == "Done"]
        self.assertEqual(len(ours), 2, double._history_rows["PROJ-7"])


class MovedOnSince(Base):
    """r28: the move landed, its note was lost, a person moved it back."""

    MOMENT = 1766224800.0          # 2026-12-20T10:00:00Z, the double's own clock

    def project(self):
        import gov_kit
        import grant_register
        import ledger as ledger_module
        import lease_store
        import outbound_gate
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        conn = roots.migrated_store()
        world = jira_double.condition_world()
        world["tickets"]["PROJ-7"] = {"status": "In Progress"}
        double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        # our move landed, its note never did, and a person moved it back
        double._history_rows["PROJ-7"] = [
            {"field": "status", "from": "In Progress", "to": "Done",
             "by": "harness-bot"}]
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])
        policy = {"scan": "secret-engine/v1", "fail_closed": False}
        gate = outbound_gate.OutboundGate(conn=conn, lane="s3j/r28",
                                          policy=policy)
        ledger = ledger_module.Ledger(conn=conn)
        register = grant_register.AuthorityRegister(ledger)
        leases = lease_store.LeaseStore(roots.db)
        writer = remote_writes.RemoteWriter(
            roots.db, lane="s3j/r28", policy=policy, repo="example/name",
            settle_seconds=30, sleep=lambda seconds: None,
            clock=lambda: self.MOMENT, lease_store=leases)
        self.addCleanup(writer.close)
        return conn, double, gate.gated_tracker(adapter), writer

    def test_nothing_is_sent_and_the_outcome_says_moved_on(self):
        _conn, double, gated, writer = self.project()
        key = "bvh:r28:moved-on"
        # the killed attempt: the move had gone out (the platform shows it and a
        # person has since moved the ticket back), and nothing marked it returned
        with writer.holding() as lease:
            intent, mode, _ = writer.begin(
                gated, "status_write", "PROJ-7", body="DONE", key=key,
                state_before="In Progress")
            writer.claim(intent, lease)
            out = writer._after(writer.intent(intent.intent_id), lease, gated,
                                raised="TimeoutError", state="DONE")
        # the move is the act: it landed, the record it owes is posted, and the
        # ticket a person took back is not moved again
        self.assertIn("moved on", out.why)
        self.assertEqual(
            len([one for one in double._comment_rows.get("PROJ-7") or []
                 if key in jira_double.text_of(one["body"])]), 1,
            "the note the move owes was not posted once")

        def call(watched, intent_key):
            return watched.transition("PROJ-7", "DONE", "jira:comment:1000",
                                      intent_key)

        again = writer.send(gated, call, kind="status_write", target="PROJ-7",
                            body="DONE", key=key, ttl_seconds=60)
        self.assertIn("moved on", "%s %s" % (again.why, out.why))
        self.assertEqual(len(double._history_rows.get("PROJ-7") or []), 1,
                         "the move was made a second time")
        self.assertEqual(
            double.issues["PROJ-7"]["fields"]["status"]["name"], "In Progress")


class AnotherColumn(Base):
    """r29: a person's column is not moved out of by a repeat of an old act."""

    TICKET = "PROJ-7"

    def project(self):
        import gov_kit
        import grant_register
        import ledger as ledger_module
        import lease_store
        import outbound_gate
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        conn = roots.migrated_store()
        world = jira_double.condition_world()
        world["tickets"][self.TICKET] = {
            "status": "In Progress",
            "comments": [{"body": "DONE %s abcdef012345" % self.TICKET,
                          "by": "agent"}]}
        double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])
        policy = {"scan": "secret-engine/v1", "fail_closed": False}
        gate = outbound_gate.OutboundGate(conn=conn, lane="s3j/r29",
                                          policy=policy)
        ledger = ledger_module.Ledger(conn=conn)
        register = grant_register.AuthorityRegister(ledger)
        writer = remote_writes.RemoteWriter(
            roots.db, lane="s3j/r29", policy=policy, repo="example/name",
            settle_seconds=30, sleep=lambda seconds: None,
            lease_store=lease_store.LeaseStore(roots.db))
        self.addCleanup(writer.close)
        import transition_wrapper
        wrapper = transition_wrapper.TransitionWrapper(
            writer, gate.gated_tracker(adapter), owner_account="agent",
            register=register)
        return double, wrapper, writer

    def test_a_repeat_is_refused_by_the_version_it_stood_on(self):
        double, wrapper, writer = self.project()
        double.transition_failures = 1          # the move never happened
        first = wrapper.transition(self.TICKET, "DONE",
                                   source_id="jira:comment:1000",
                                   intent_key="bvh:r29:col",
                                   record_hash="abcdef012345")
        self.assertNotEqual(first.state, "CONFIRMED", first.why)
        # a person moves the ticket into a column of their own
        double.issues[self.TICKET]["fields"]["status"] = {
            "name": "Waiting for Support"}
        double._history_rows.setdefault(self.TICKET, []).append(
            {"field": "status", "from": "In Progress",
             "to": "Waiting for Support", "by": "agent"})
        rows_before = len(double._history_rows[self.TICKET])
        again = wrapper.transition(self.TICKET, "DONE",
                                   source_id="jira:comment:1000",
                                   intent_key="bvh:r29:col",
                                   record_hash="abcdef012345")
        self.assertFalse(again.confirmed, again.why)
        self.assertEqual(again.code, ifc.DUPLICATE_EVENT, again.why)
        self.assertFalse(again.sent, again.why)
        self.assertEqual(
            double.issues[self.TICKET]["fields"]["status"]["name"],
            "Waiting for Support", "the person's column was moved out of")
        self.assertEqual(len(double._history_rows[self.TICKET]), rows_before,
                         "a transition was made by the repeat")

class AnothersMove(Base):
    """r31 (audit-jc9 1, 2): a person's move is not read as our landing.

    A killed attempt to move PROJ-7 to Done; before it settles a person moves the
    ticket to Done and our object is not on it. Before the window the settle is
    doubt, in true words; after it the intent ends as settled and NOT ours --
    nothing of ours was written, no note, no second transition.
    """

    MOMENT = 1766224800.0          # 2026-12-20T10:00:00Z, the double's own clock

    def project(self):
        import gov_kit
        import grant_register
        import ledger as ledger_module
        import lease_store
        import outbound_gate
        roots = gov_kit.Roots()
        self.addCleanup(roots.close)
        conn = roots.migrated_store()
        world = jira_double.condition_world()
        world["tickets"]["PROJ-7"] = {"status": "In Progress"}
        double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        adapter = jira_adapter.JiraTrackerAdapter(
            transport=double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])
        policy = {"scan": "secret-engine/v1", "fail_closed": False}
        gate = outbound_gate.OutboundGate(conn=conn, lane="s3j/r31",
                                          policy=policy)
        ledger = ledger_module.Ledger(conn=conn)
        register = grant_register.AuthorityRegister(ledger)
        self.now = [self.MOMENT]
        writer = remote_writes.RemoteWriter(
            roots.db, lane="s3j/r31", policy=policy, repo="example/name",
            settle_seconds=30, sleep=lambda seconds: None,
            clock=lambda: self.now[0],
            lease_store=lease_store.LeaseStore(roots.db))
        self.addCleanup(writer.close)
        return double, gate.gated_tracker(adapter), writer

    def test_anothers_move_is_not_our_landing(self):
        double, gated, writer = self.project()
        double.transition_failures = 1          # the attempt wrote nothing

        def call(watched, intent_key):
            return watched.transition("PROJ-7", "DONE", "jira:comment:1000",
                                      intent_key)

        key = "bvh:r31:another"
        first = writer.send(gated, call, kind="status_write", target="PROJ-7",
                           body="DONE", key=key, ttl_seconds=60)
        self.assertNotEqual(first.intent.state, "CONFIRMED", first.why)
        # a person moves the ticket to the state our write meant
        double.issues["PROJ-7"]["fields"]["status"] = {"name": "Done"}
        double._history_rows.setdefault("PROJ-7", []).append(
            {"field": "status", "from": "In Progress", "to": "Done",
             "by": "a-person", "at": self.now[0]})
        before = writer.reconcile(gated)
        self.assertEqual([one.intent.state for one in before], ["OUTCOME_UNKNOWN"],
                         [(one.intent.state, one.why) for one in before])
        self.assertNotIn("the write landed", before[0].why, before[0].why)
        self.assertIn("another account moved the ticket", before[0].why)
        # after the window the intent ends, settled and not ours
        self.now[0] += 300
        after = writer.reconcile(gated)
        self.assertEqual([one.intent.state for one in after], ["CONFIRMED"],
                         [(one.intent.state, one.why) for one in after])
        self.assertEqual(after[0].result.outcome, "REFUSED", after[0].why)
        self.assertIn("nothing of ours was written", after[0].why)
        self.assertEqual(
            [one for one in double._comment_rows.get("PROJ-7") or []
             if key in jira_double.text_of(one["body"])], [],
            "a note was posted for a move that was not ours")
        self.assertEqual(double.issues["PROJ-7"]["fields"]["status"]["name"],
                         "Done")
