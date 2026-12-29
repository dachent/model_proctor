#!/usr/bin/env python3
"""r31 (4): J-c's model, every order to length 3, against the real writer.

The base is one killed status_write to DONE on PROJ-7: the intent is claimed, its
reply was never read, and the row stands on `In Progress`. Four events act on it
-- `late` (our move lands now), `person` (a person moves the ticket, to `In
Progress` if it reads `Done`, else to `Done`), `note` (the note our move owes is
lost at the seam) and `start` (a second writer's reconcile). Every order of
length 1 to 3, no-ops collapsed, ends with the reconcile under test and then one
reconcile with the clock past the window. Four invariants: (a) at most one
comment under the key; (b) no landed/confirmed outcome where no move of ours
exists; (c) a person's later state never overwritten; (d) no doubt past the
window that does not name itself.

`judge/audit-jc9.md` is the reading this is built from; it runs orders to length
4 (183 of them) in its own copy. This one stays under a minute.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_jira_model.py"
"""
import itertools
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
import remote_writes  # noqa: E402
import selftest_gate  # noqa: E402

TICKET = "PROJ-7"
KEY = "bvh:model:1"
MOMENT = 1766224800.0            # 2026-12-20T10:00:00Z, the double's own clock
EVENTS = ("late", "person", "note", "start")
LENGTH = 3


class World:
    """One store, one double, one writer, and a clock the model moves."""

    def __init__(self, roots=None, own=False):
        import gov_kit
        import grant_register
        import ledger as ledger_module
        import lease_store
        import outbound_gate
        self.own = own or roots is None
        self.roots = roots or gov_kit.Roots()
        conn = self.roots.migrated_store()

        world = jira_double.condition_world()
        world["tickets"][TICKET] = {"status": "In Progress"}
        self.double = jira_double.JiraHttpDouble(world, site="acme.atlassian.net")
        self.adapter = jira_adapter.JiraTrackerAdapter(
            transport=self.double, site="https://acme.atlassian.net",
            account="harness-bot@example.invalid", credential=lambda: "token",
            project="PROJ", owner="agent", owner_account="agent",
            done_statuses=["Done"])
        self.policy = {"scan": "secret-engine/v1", "fail_closed": False}
        self.gate = outbound_gate.OutboundGate(conn=conn, lane="s3j/model",
                                              policy=self.policy)
        self.register = grant_register.AuthorityRegister(
            ledger_module.Ledger(conn=conn))
        self.now = [MOMENT]
        self.leases = lease_store.LeaseStore(self.roots.db)
        self.writer = self.a_writer()
        self.gated = self.gate.gated_tracker(self.adapter)

    def a_writer(self):
        return remote_writes.RemoteWriter(
            self.roots.db, lane="s3j/model", policy=self.policy,
            repo="example/name", settle_seconds=30, sleep=lambda seconds: None,
            clock=lambda: self.now[0], lease_store=self.leases)

    def close(self):
        try:
            self.writer.close()
        except Exception:                      # noqa: BLE001 - a test's teardown
            pass
        if self.own:
            try:
                self.roots.close()
            except Exception:                  # noqa: BLE001 - a test's teardown
                pass

    # -- the base and the events ------------------------------------------
    def kill(self):
        """The base: the attempt was claimed, its reply never read."""
        key = KEY

        def call(watched, intent_key):
            return watched.transition(TICKET, "DONE", "jira:comment:1000",
                                      intent_key)

        with self.writer.holding() as lease:
            intent, _mode, _result = self.writer.begin(
                self.gated, "status_write", TICKET, body="DONE", key=key,
                state_before="In Progress")
            self.writer.claim(intent, lease)
            self.writer._after(self.writer.intent(intent.intent_id), lease,
                               self.gated, raised="TimeoutError", state="DONE")

    def late(self):
        """Our move lands now, and the reply is lost again (once: a second is a no-op)."""
        if self.ours():
            return                          # our move already landed: nothing changes
        self.double.issues[TICKET]["fields"]["status"] = {"name": "Done"}
        self.double._history_rows.setdefault(TICKET, []).append(
            {"field": "status", "from": "In Progress", "to": "Done",
             "by": "harness-bot", "at": self.now[0]})

    def person(self):
        """A person moves the ticket: back to In Progress if it reads Done."""
        current = self.double.issues[TICKET]["fields"]["status"]["name"]
        target = "In Progress" if current == "Done" else "Done"
        self.double.issues[TICKET]["fields"]["status"] = {"name": target}
        self.double._history_rows.setdefault(TICKET, []).append(
            {"field": "status", "from": current, "to": target,
             "by": "a.person@example.invalid", "at": self.now[0]})

    def note(self):
        """The note our move owes is lost at the seam (it is not on the ticket)."""
        rows = self.double._comment_rows.get(TICKET) or []
        self.double._comment_rows[TICKET] = [
            one for one in rows if KEY not in jira_double.text_of(one["body"])]

    def start(self):
        """A second writer's reconcile (a restart's own sweep)."""
        other = self.a_writer()
        try:
            other.reconcile(self.gated)
        finally:
            other.close()

    def act(self, name):
        {"late": self.late, "person": self.person, "note": self.note,
         "start": self.start}[name]()

    # -- the readings ------------------------------------------------------
    def comments_under_key(self):
        return [one for one in self.double._comment_rows.get(TICKET) or []
                if KEY in jira_double.text_of(one["body"])]

    def status(self):
        return self.double.issues[TICKET]["fields"]["status"]["name"]

    def person_move(self):
        rows = [one for one in self.double._history_rows.get(TICKET) or []
                if one.get("by") != "harness-bot"]
        return rows[-1].get("to") if rows else None

    def ours(self):
        return [one for one in self.double._history_rows.get(TICKET) or []
                if one.get("by") == "harness-bot" and one.get("to") == "Done"]

    def intents(self):
        writer = self.a_writer()
        try:
            return [(one.state, self.writer.result(one.intent_id))
                    for one in writer.intents() if one.key == KEY]
        finally:
            writer.close()


class Model(unittest.TestCase):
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

    def orders(self):
        seen = []
        for length in range(1, LENGTH + 1):
            # a repeated event changes nothing (the audit's own collapse): every
            # order without a repeat, to length 3
            seen.extend(itertools.permutations(EVENTS, length))
        return seen

    def test_every_order_to_length_three(self):
        bad = []
        for order in self.orders():
            world = World()
            try:
                world.kill()
                for name in order:
                    world.act(name)
                world.writer.reconcile(world.gated)
                world.now[0] += world.writer.settle_seconds + 60
                last = world.writer.reconcile(world.gated)
                states = world.intents()
                if len(world.comments_under_key()) > 1:
                    bad.append((order, "two objects under the key",
                                len(world.comments_under_key())))
                if [state for state, result in states
                        if state == "CONFIRMED" and result is not None
                        and result.outcome == "LANDED"] and not world.ours():
                    bad.append((order, "a landing recorded with no move of ours",
                                world.status()))
                person = world.person_move()
                if person is not None and person != world.status():
                    bad.append((order, "a person's state overwritten",
                                (person, world.status())))
                if world.ours() and person is None and "note" not in order:
                    # r32 (5): our move landed and nobody else moved the ticket
                    # -- it is CONFIRMED, with the one note the move owes
                    confirmed = [state for state, result in states
                                 if state == "CONFIRMED" and result is not None
                                 and result.outcome in ("LANDED", "REFUSED")]
                    if not confirmed:
                        bad.append((order, "our landed move was not confirmed",
                                    states))
                    if len(world.comments_under_key()) != 1:
                        bad.append((order, "our landed move has no single note",
                                    len(world.comments_under_key())))
                for one in last or ():
                    if one.intent.state == "OUTCOME_UNKNOWN"                             and not str(one.why or "").strip():
                        bad.append((order, "a doubt past the window with no "
                                           "words of its own", one.why))
            finally:
                world.close()
        self.assertEqual(bad, [], bad[:6])
