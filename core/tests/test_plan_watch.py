#!/usr/bin/env python3
"""PLN-5 on S-PLN-A's fake: the run's own digest, and only the owner ends it.

What this suite pins (plan line 192; 5.1 R096; the review of f4a2b18):

  * the reference is the digest the **run** started on, not "whatever is
    current now": a run codes A, the owner edits to B, the plan home adopts B
    — the watch still pauses, because the run is coding a plan the home no
    longer holds (B5);
  * one different digest is one pause; a second, different edit while paused is
    recorded too, and a kill between the state and the event is finished by the
    next tick (B10);
  * an unreadable read is neither a change nor a pass; a planless home is a
    removal and pauses; the owner's revert is recorded once;
  * `resume` ends only a plan pause, and only for a source the authority
    register knows as the owner's word; the run's digest becomes the accepted
    one, written in the same unit as the state (R5, C9).

Every database is created under a temporary directory; the environment and the
working directory are left as the module found them.

Run: python -m unittest discover -s core/tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests" / "fakes"))

import grant_register  # noqa: E402
import incidents_migrate  # noqa: E402
import incidents  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
import plan_watch  # noqa: E402
from fake_tracker import TICKET, FakeTracker  # noqa: E402

CLI = ROOT / "core" / "plan_watch.py"
APPROVED = ("## Implementation Plan\n"
            "Status: APPROVED\n"
            "1. Add the setting to the config.\n")
OWNER_SOURCE = "github:comment:7"
RUN = "RUN-1"

_MODULE_ENV = {}


def setUpModule():
    _MODULE_ENV.clear()
    _MODULE_ENV.update(os.environ)
    _MODULE_ENV["cwd"] = os.getcwd()


def tearDownModule():
    changed = sorted(key for key in set(_MODULE_ENV) | set(os.environ)
                     if key != "cwd" and _MODULE_ENV.get(key) != os.environ.get(key))
    left = [] if os.getcwd() == _MODULE_ENV["cwd"] else ["cwd"]
    if changed or left:
        raise AssertionError("the module left its environment changed: %s"
                             % sorted(changed + left))


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnw-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "control.db"
        store = ledger_module.Ledger.create(self.db)
        conn = store.connection()
        store.create_ticket(conn, TICKET, "A fixture ticket",
                            at="2026-12-24T00:00:00")
        store.open_run(conn, RUN, TICKET, at="2026-12-24T00:10:00")
        store.advance_run(conn, RUN, "ACTIVE", 1, at="2026-12-24T00:11:00")
        self.started = plan_home.digest_of(APPROVED)
        # the run's start event, as S7a-B's dispatch writes it (R4)
        store.append(conn, ifc.Event(
            event_id="run-start-1", kind="decision", entity_type="run",
            entity_id=RUN, at="2026-12-24T00:11:00", ticket_key=TICKET,
            run_id=RUN, evidence_hash=self.started,
            payload={"plan_digest": self.started, "cause": "dispatch_start"}),
            store.current_revision(conn, "run", RUN))
        store.close()
        self.store = ledger_module.Ledger.open(self.db)
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.fake = FakeTracker()
        self.fake.plans.clear()

    def plan(self, body=APPROVED, version="v1",
             locator="tracker:%s/comment/9" % TICKET):
        plan = ifc.PlanView(locator=locator, digest=plan_home.digest_of(body),
                            version=version, body=body)
        self.fake.comments[TICKET] = [ifc.Comment(
            comment_id="9", author_id="acct-owner",
            at="2026-12-23T00:00:00", body=body)]
        return plan

    def watch(self, plan=None, raises=None, adapter=None):
        if adapter is not None:
            return plan_watch.watch(adapter, self.store, self.conn, RUN,
                                    at="2026-12-24T00:30:00")
        if plan is not None:
            self.fake.plans[TICKET] = plan
        if raises is not None:
            class Refusing(FakeTracker):
                def read_plan(self, key):
                    raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                               raises, "refused")
            return plan_watch.watch(Refusing(), self.store, self.conn, RUN,
                                    at="2026-12-24T00:30:00")
        return plan_watch.watch(self.fake, self.store, self.conn, RUN,
                                at="2026-12-24T00:30:00")

    def run_row(self):
        return dict(self.conn.execute("SELECT * FROM runs WHERE id=?",
                                      (RUN,)).fetchone())

    def events(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='plan_watch' "
            "ORDER BY seq").fetchall()]

    def owner_ruling(self, digest, source=OWNER_SOURCE):
        grant_register.AuthorityRegister(self.store).record_ruling(
            ifc.Ruling(ruling_id="RU-1", kind="owner_rule",
                       text=plan_home.owner_line(TICKET, digest),
                       text_hash="h" * 64,
                       source_id=source, author_kind="owner"))


class Pause(_Base):
    def test_an_unchanged_plan_does_not_pause(self):
        answer = self.watch(self.plan())
        self.assertEqual(answer.status, plan_watch.UNCHANGED)
        self.assertEqual(self.run_row()["state"], "ACTIVE")
        self.assertEqual(self.events(), [])

    def test_a_new_digest_pauses_and_a_label_edit_does_not(self):
        # a label or comment edit leaves read_plan answering the same plan
        same = self.watch(self.plan())
        self.assertEqual(same.status, plan_watch.UNCHANGED)
        answer = self.watch(self.plan(body=APPROVED + "2. A new step.\n"))
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        self.assertIn("digest_moved", answer.reasons)
        self.assertEqual(self.run_row()["state"], "PAUSED")
        self.assertEqual(answer.run_digest, self.started)
        (event,) = self.events()
        payload = json.loads(event["payload"])
        self.assertEqual(payload["cause"], "plan_change")
        self.assertEqual(payload["run_digest"], self.started)
        self.assertNotEqual(payload["digest_now"], self.started)
        self.assertTrue(payload["owner_act_required"])

    def test_the_home_adopting_a_new_plan_does_not_hide_the_change(self):
        # B5: the run codes A; the owner edits to B; the plan home adopts B
        # before this tick — the watch still compares with the run's digest
        moved = APPROVED + "2. The owner's edit.\n"
        self.fake.plans[TICKET] = self.plan(body=moved, version="v2")
        plan_home.existing_or_draft(
            self.fake, self.store, self.conn, TICKET,
            {"kind": "comment", "allowed_authors": ["acct-owner"]})
        answer = self.watch()
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        self.assertEqual(self.run_row()["state"], "PAUSED")

    def test_a_planless_home_pauses(self):
        answer = self.watch(None)          # the fake's empty answer
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        self.assertIn("plan_removed", answer.reasons)
        self.assertEqual(self.run_row()["state"], "PAUSED")

    def test_an_unreadable_read_does_not_pause(self):
        answer = self.watch(raises=ifc.ADAPTER_UNKNOWN)
        self.assertEqual(answer.status, plan_watch.UNREADABLE)
        self.assertIn("adapter_unknown", answer.detail)
        self.assertEqual(self.run_row()["state"], "ACTIVE")
        self.assertEqual(self.events(), [])

    def test_a_refused_read_is_not_a_removed_plan(self):
        answer = self.watch(raises=ifc.ADAPTER_REFUSED)
        self.assertEqual(answer.status, plan_watch.UNREADABLE)
        self.assertEqual(self.run_row()["state"], "ACTIVE")

    def test_one_change_is_recorded_once(self):
        moved = self.plan(body=APPROVED + "2. A new step.\n")
        first = self.watch(moved)
        self.assertTrue(first.recorded)
        second = self.watch(moved)
        self.assertEqual(second.status, plan_watch.MATERIAL)
        self.assertFalse(second.recorded)
        self.assertEqual(len(self.events()), 1)

    def test_a_second_different_edit_while_paused_is_recorded(self):
        self.watch(self.plan(body=APPROVED + "2. First edit.\n"))
        second = self.watch(self.plan(body=APPROVED + "3. Second edit.\n"))
        self.assertTrue(second.recorded)
        facts = [json.loads(row["payload"]) for row in self.events()]
        self.assertEqual(len(facts), 2)
        self.assertNotEqual(facts[0]["digest_now"], facts[1]["digest_now"])

    def test_a_pause_whose_event_was_lost_is_finished_by_the_next_tick(self):
        self.store.advance_run(self.conn, RUN, "PAUSED",
                               self.store.current_revision(self.conn, "run",
                                                           RUN),
                               at="2026-12-24T00:29:00")
        self.assertEqual(self.events(), [])
        answer = self.watch(self.plan(body=APPROVED + "2. A new step.\n"))
        self.assertTrue(answer.recorded)
        self.assertEqual(len(self.events()), 1)

    def test_a_revert_is_recorded(self):
        self.watch(self.plan(body=APPROVED + "2. A new step.\n"))
        self.assertEqual(self.run_row()["state"], "PAUSED")
        answer = self.watch(self.plan())     # the owner put it back
        self.assertEqual(answer.status, plan_watch.REVERTED)
        self.assertTrue(answer.recorded)
        self.assertEqual(self.run_row()["state"], "PAUSED",
                         "the pause stands until the owner resumes")

    def test_a_run_without_a_start_digest_is_not_watched(self):
        class Missing(FakeTracker):
            pass

        with self.assertRaises(plan_watch.PlanRefused) as caught:
            plan_watch.watch(Missing(), self.store, self.conn, "RUN-9")
        self.assertEqual(caught.exception.code, plan_watch.PLAN_WATCH_REFUSED)


class Resume(_Base):
    def pause(self):
        answer = self.watch(self.plan(body=APPROVED + "2. A new step.\n"))
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        return answer

    def test_a_pause_ends_only_by_the_owners_act(self):
        paused = self.pause()
        for source in (None, "", "   ", "github:comment:99"):
            with self.assertRaises(plan_watch.PlanRefused) as caught:
                plan_watch.resume(self.store, self.conn, RUN, source, home=self.fake,
                                  at="2026-12-24T00:40:00")
            self.assertEqual(caught.exception.code,
                             plan_watch.PLAN_PAUSE_OWNER_ONLY)
            self.assertEqual(self.run_row()["state"], "PAUSED")
        self.owner_ruling(paused.digest_now)
        done = plan_watch.resume(self.store, self.conn, RUN, OWNER_SOURCE, home=self.fake,
                                 at="2026-12-24T00:41:00")
        self.assertEqual(done.status, plan_watch.RESUMED)
        self.assertEqual(self.run_row()["state"], "ACTIVE")
        self.assertEqual(plan_watch.run_digest(self.conn, RUN),
                         done.accepted_digest, "the run's digest is the one the "
                         "owner accepted")

    def test_after_a_resume_the_accepted_plan_does_not_pause_again(self):
        moved = self.plan(body=APPROVED + "2. A new step.\n")
        paused = self.pause()
        self.owner_ruling(paused.digest_now)
        plan_watch.resume(self.store, self.conn, RUN, OWNER_SOURCE, home=self.fake,
                          at="2026-12-24T00:41:00")
        answer = self.watch(moved)
        self.assertEqual(answer.status, plan_watch.UNCHANGED)
        self.assertEqual(self.run_row()["state"], "ACTIVE")

    def test_another_kind_of_pause_is_not_ended_by_resume(self):
        self.store.advance_run(self.conn, RUN, "PAUSED",
                               self.store.current_revision(self.conn, "run",
                                                           RUN),
                               at="2026-12-24T00:20:00",
                               reason="the budget is spent")
        self.owner_ruling("b" * 64)
        with self.assertRaises(plan_watch.PlanRefused) as caught:
            plan_watch.resume(self.store, self.conn, RUN, OWNER_SOURCE)
        self.assertIn("no open plan pause", caught.exception.detail)
        self.assertEqual(self.run_row()["state"], "PAUSED")

    def test_a_run_that_is_not_paused_is_refused(self):
        with self.assertRaises(plan_watch.PlanRefused):
            plan_watch.resume(self.store, self.conn, RUN, OWNER_SOURCE)

    def test_the_state_and_the_event_are_one_unit(self):
        paused = self.pause()
        self.owner_ruling(paused.digest_now)
        plan_watch.resume(self.store, self.conn, RUN, OWNER_SOURCE, home=self.fake,
                          at="2026-12-24T00:41:00")
        facts = [json.loads(row["payload"]) for row in self.events()]
        self.assertEqual(facts[-1]["status"], plan_watch.RESUMED)
        self.assertEqual(facts[-1]["state_from"], "PAUSED")
        self.assertEqual(facts[-1]["state_to"], "ACTIVE")


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnw-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, flag, document, relative=False):
        path = self.tmp / "watch.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        cwd = str(self.tmp) if relative else str(ROOT)
        return subprocess.run([sys.executable, str(CLI), flag,
                               "watch.json" if relative else str(path)],
                              capture_output=True, text=True, timeout=180,
                              cwd=cwd)

    def document(self, **extra):
        body = {"ticket": {"key": TICKET},
                "run": {"id": RUN, "plan_digest": "a" * 64},
                "current_plan": {"digest": "a" * 64,
                                 "locator": "tracker:PROJ-1/comment/9",
                                 "version": "v1", "author_source": "owner"},
                "current": {"locator": "tracker:PROJ-1/comment/9",
                            "digest": "a" * 64, "version": "v1"},
                "owner_source_id": ""}
        body.update(extra)
        return body

    def paused_document(self, **extra):
        body = self.document(
            run={"id": RUN, "plan_digest": "a" * 64,
                 "paused_for_plan_digest": "b" * 64},
            current={"locator": "comment:proj-1-v2", "digest": "b" * 64,
                     "version": "v2"})
        body.update(extra)
        return body

    def test_a_resume_without_an_owner_exits_one(self):
        done = self.run_cli("--resume", self.paused_document())
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"],
                         plan_watch.PLAN_PAUSE_OWNER_ONLY)

    def test_a_resume_with_the_owners_go_exits_zero(self):
        done = self.run_cli("--resume", self.paused_document(
            owner_source_id="github:comment:7",
            rulings=[{"id": "RU-1", "source_id": "github:comment:7",
                      "text": "PLAN PROJ-1 " + "b" * 64}]))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["status"], plan_watch.RESUMED)
        self.assertEqual(report["accepted_digest"], "b" * 64)

    def test_an_unchanged_watch_exits_zero(self):
        done = self.run_cli("--watch", self.document(), relative=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"],
                         plan_watch.UNCHANGED)

    def test_a_moved_digest_answers_material(self):
        done = self.run_cli("--watch", self.document(
            current={"locator": "tracker:PROJ-1/comment/9", "digest": "b" * 64,
                     "version": "v2"}))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["status"], plan_watch.MATERIAL)
        self.assertIn("digest_moved", report["reasons"])

    def test_a_wrong_shape_is_one_typed_refusal(self):
        for document in (["not", "an", "object"],
                         {"ticket": "PROJ-1"},
                         {"ticket": {"key": TICKET}, "run": "RUN-1"},
                         self.document(current={"locator": "x", "digest": 7})):
            with self.assertRaises((ifc.InterfaceRefused,
                                    plan_watch.PlanRefused)) as caught:
                plan_watch.classify(document,
                                    resume_act="owner_source_id" in document)
            self.assertTrue(caught.exception.code)
        done = self.run_cli("--watch", {"ticket": "PROJ-1"})
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stderr.strip(), "")

    def test_one_owner_plan_scan_pauses_nothing_when_it_is_the_runs(self):
        # the shipped entry point over a real store, and the run's own plan
        done = self.run_cli("--watch", self.document())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
