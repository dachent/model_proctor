#!/usr/bin/env python3
"""PLN-5: a material plan change during coding pauses the run.

What this suite pins (plan line 192, PLN-5; 5.1 R096 as it names PLN-3's edit
race — the pause is observed, never claimed from a code path):

  * a material edit pauses the run — the published plan's digest moved, or the
    same body now lives under a new locator (the dispatch is bound to locator
    **and** digest, so a moved locator is material even with the same words);
  * an unrelated ticket edit does not pause: a label or a comment leaves
    `read_plan` answering the same locator and digest, and the run goes on;
  * the pause re-verifies the digest — the record holds the digest before, the
    digest read now and when it was read — and it never adopts the new plan:
    the published row is left as it was published;
  * a plan that cannot be read is neither a change nor a pass ("unreadable"),
    and a run that cannot be paused is refused rather than reported paused;
  * a pause ends only by the owner's act: `resume` needs an owner source, the
    watcher never resumes on its own, and the event that ends the pause names
    the source.

The adapter here is a local fake (`FakeTracker`): S-PLN-A's shared fakes were
not on the branch when this lane was cut, and the lane report says so.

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

import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
import plan_watch  # noqa: E402

CLI = ROOT / "core" / "plan_watch.py"
APPROVED = ("## Implementation Plan\n"
            "Status: APPROVED\n"
            "1. Add the setting to the config.\n")
OWNER = "owner-comment-7"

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


class FakeTracker(object):
    """The plan home as the tracker answers it now: a plan, none, or a refusal.

    A home that holds no plan answers an empty `PlanView` (the lead's ruling);
    a refusal means "not known" and is neither a change nor a pass.
    """

    def __init__(self, plan=None, raises=None):
        self.plan = plan
        self.raises = raises
        self.reads = 0

    def read_plan(self, key):
        self.reads += 1
        if self.raises is not None:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       self.raises, "unreadable")
        if self.plan is None:
            return ifc.PlanView(locator="", digest="", version="", body=None)
        return self.plan


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnw-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = ledger_module.Ledger.create(self.tmp / "control.db")
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.store.create_ticket(self.conn, "DEMO-1", "A fixture ticket",
                                 at="2026-12-24T00:00:00")
        self.run_id = "RUN-1"
        self.store.open_run(self.conn, self.run_id, "DEMO-1",
                            at="2026-12-24T00:10:00")
        self.store.advance_run(self.conn, self.run_id, "ACTIVE", 1,
                               at="2026-12-24T00:11:00")
        self.published_body = APPROVED
        self.store.record_plan(
            self.conn, "plan-1", "DEMO-1", "tracker:DEMO-1/comment/1",
            plan_home.digest_of(self.published_body), state="VERIFIED",
            digest_source="read_back", at="2026-12-24T00:20:00")

    def plan(self, body=None, digest=None, locator="tracker:DEMO-1/comment/1"):
        body = body if body is not None else self.published_body
        return ifc.PlanView(locator=locator,
                            digest=digest if digest is not None
                            else plan_home.digest_of(body),
                            version="v1", body=body)

    def run_row(self):
        return dict(self.conn.execute("SELECT * FROM runs WHERE id=?",
                                      (self.run_id,)).fetchone())

    def watch(self, plan=None, raises=None):
        return plan_watch.watch(FakeTracker(plan, raises=raises), self.store,
                                self.conn, self.run_id,
                                at="2026-12-24T00:30:00")

    def events(self, kind="plan_watch"):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM events WHERE entity_type=? ORDER BY seq",
            (kind,)).fetchall()]


class Pause(_Base):
    def test_a_new_digest_pauses_and_a_label_edit_does_not(self):
        # a label or a comment edit leaves the plan as it was
        same = self.watch(self.plan())
        self.assertEqual(same.status, plan_watch.UNCHANGED)
        self.assertEqual(self.run_row()["state"], "ACTIVE")
        # the owner changes the plan's text
        answer = self.watch(self.plan(body=APPROVED + "2. And a new step.\n"))
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        self.assertIn("digest_moved", answer.reasons)
        self.assertEqual(self.run_row()["state"], "PAUSED")
        self.assertEqual(answer.digest_before,
                         plan_home.digest_of(self.published_body))
        self.assertNotEqual(answer.digest_now, answer.digest_before)
        (event,) = self.events()
        payload = json.loads(event["payload"])
        self.assertEqual(payload["digest_before"], answer.digest_before)
        self.assertEqual(payload["digest_now"], answer.digest_now)
        self.assertTrue(payload["owner_act_required"])

    def test_the_same_body_under_a_new_locator_pauses(self):
        answer = self.watch(self.plan(locator="tracker:DEMO-1/comment/2"))
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        self.assertIn("locator_moved", answer.reasons)
        self.assertEqual(self.run_row()["state"], "PAUSED")

    def test_a_removed_plan_pauses(self):
        answer = self.watch(None)          # the empty view: the home holds none
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        self.assertIn("plan_removed", answer.reasons)
        self.assertEqual(self.run_row()["state"], "PAUSED")

    def test_half_a_plan_is_not_a_change(self):
        half = ifc.PlanView(locator="tracker:DEMO-1/comment/1", digest="",
                            version="v1", body=None)
        answer = self.watch(half)
        self.assertEqual(answer.status, plan_watch.UNREADABLE)
        self.assertIn("half a plan", answer.detail)
        self.assertEqual(self.run_row()["state"], "ACTIVE")

    def test_the_run_is_not_paused_twice_for_the_same_change(self):
        moved = self.plan(body=APPROVED + "2. And a new step.\n")
        first = self.watch(moved)
        self.assertTrue(first.recorded)
        second = self.watch(moved)
        self.assertEqual(second.status, plan_watch.MATERIAL)
        self.assertFalse(second.recorded)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.run_row()["state"], "PAUSED")

    def test_a_pause_whose_event_was_lost_is_finished_by_the_next_tick(self):
        # a kill between the run's state and the decision leaves exactly this:
        # paused, with no record of why. The next tick writes the record, and
        # does not leave the pause unrecorded.
        self.store.advance_run(self.conn, self.run_id, "PAUSED", 2,
                               at="2026-12-24T00:29:00")
        self.assertEqual(self.events(), [])
        answer = self.watch(self.plan(body=APPROVED + "2. And a new step.\n"))
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        self.assertTrue(answer.recorded)
        self.assertEqual(answer.run_state, "PAUSED")
        (event,) = self.events()
        self.assertTrue(json.loads(event["payload"])["owner_act_required"])

    def test_the_published_row_is_never_replaced_by_the_change(self):
        self.watch(self.plan(body=APPROVED + "2. And a new step.\n"))
        (row,) = self.conn.execute("SELECT * FROM plans").fetchall()
        self.assertEqual(row["digest"], plan_home.digest_of(self.published_body))
        self.assertEqual(row["state"], "VERIFIED")


class Watch(_Base):
    def test_an_unreadable_plan_does_not_pause_and_is_not_unchanged(self):
        answer = self.watch(raises=ifc.ADAPTER_UNKNOWN)
        self.assertEqual(answer.status, plan_watch.UNREADABLE)
        self.assertIn("adapter_unknown", answer.detail)
        self.assertEqual(self.run_row()["state"], "ACTIVE")
        self.assertEqual(self.events(), [])

    def test_a_refused_read_is_not_a_removed_plan(self):
        # the lead's ruling: a refusal means "not known", never "the plan is
        # gone", so nothing is paused on it
        answer = self.watch(raises=ifc.ADAPTER_REFUSED)
        self.assertEqual(answer.status, plan_watch.UNREADABLE)
        self.assertEqual(self.run_row()["state"], "ACTIVE")
        self.assertEqual(self.events(), [])

    def test_no_verified_plan_is_refused(self):
        self.conn.execute("UPDATE plans SET state='DRAFT'")
        self.conn.commit()
        with self.assertRaises(plan_watch.PlanRefused) as caught:
            self.watch(self.plan())
        self.assertEqual(caught.exception.code, plan_watch.PLAN_WATCH_REFUSED)
        self.assertIn("verified", caught.exception.detail)

    def test_a_run_that_cannot_pause_is_refused(self):
        self.store.advance_run(self.conn, self.run_id, "COMPLETE", 2,
                               at="2026-12-24T00:25:00")
        with self.assertRaises(plan_watch.PlanRefused) as caught:
            self.watch(self.plan(body=APPROVED + "2. And a new step.\n"))
        self.assertEqual(caught.exception.code, plan_watch.PLAN_WATCH_REFUSED)
        self.assertIn("COMPLETE", caught.exception.detail)


class Resume(_Base):
    def pause(self):
        answer = self.watch(self.plan(body=APPROVED + "2. And a new step.\n"))
        self.assertEqual(answer.status, plan_watch.MATERIAL)
        return answer

    def test_a_pause_ends_only_by_the_owners_act(self):
        self.pause()
        for source in (None, "", "   "):
            with self.assertRaises(plan_watch.PlanRefused) as caught:
                plan_watch.resume(self.store, self.conn, self.run_id, source,
                                  at="2026-12-24T00:40:00")
            self.assertEqual(caught.exception.code,
                             plan_watch.PLAN_PAUSE_OWNER_ONLY)
            self.assertEqual(self.run_row()["state"], "PAUSED")
        done = plan_watch.resume(self.store, self.conn, self.run_id, OWNER,
                                 at="2026-12-24T00:41:00")
        self.assertEqual(done.status, plan_watch.RESUMED)
        self.assertEqual(done.owner_source_id, OWNER)
        self.assertEqual(self.run_row()["state"], "ACTIVE")
        resumed = [event for event in self.events()
                   if json.loads(event["payload"]).get("status") == "resumed"]
        self.assertEqual(len(resumed), 1)
        self.assertEqual(json.loads(resumed[0]["payload"])["owner_source_id"],
                         OWNER)

    def test_the_watcher_does_not_resume_by_itself(self):
        moved = self.plan(body=APPROVED + "2. And a new step.\n")
        self.pause()
        # the next tick sees the same material plan and leaves the run paused
        self.watch(moved)
        self.assertEqual(self.run_row()["state"], "PAUSED")
        plan_watch.resume(self.store, self.conn, self.run_id, OWNER,
                          at="2026-12-24T00:41:00")
        # a resume that accepted nothing pauses again on the next tick: the
        # owner's act ends the pause, it does not adopt the new plan
        again = self.watch(moved)
        self.assertEqual(again.status, plan_watch.MATERIAL)
        self.assertTrue(again.recorded)
        self.assertEqual(self.run_row()["state"], "PAUSED")

    def test_a_resume_of_a_run_that_is_not_paused_is_refused(self):
        with self.assertRaises(plan_watch.PlanRefused) as caught:
            plan_watch.resume(self.store, self.conn, self.run_id, OWNER,
                              at="2026-12-24T00:41:00")
        self.assertEqual(caught.exception.code, plan_watch.PLAN_WATCH_REFUSED)
        self.assertIn("not paused", caught.exception.detail)

    def test_an_unknown_run_is_refused(self):
        with self.assertRaises(plan_watch.PlanRefused):
            plan_watch.resume(self.store, self.conn, "RUN-9", OWNER)
        with self.assertRaises(plan_watch.PlanRefused):
            plan_watch.watch(FakeTracker(self.plan()), self.store, self.conn,
                             "RUN-9")


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnw-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, flag, document):
        path = self.tmp / "watch.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), flag, str(path)],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(ROOT))

    def document(self, **extra):
        body = {"published": {"locator": "tracker:DEMO-1/comment/1",
                              "digest": "a" * 64},
                "current": {"locator": "tracker:DEMO-1/comment/1",
                            "digest": "a" * 64}}
        body.update(extra)
        return body

    def test_a_pause_without_an_owner_source_exits_one(self):
        done = self.run_cli("--resume", self.document())
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"],
                         plan_watch.PLAN_PAUSE_OWNER_ONLY)

    def test_an_owner_source_exits_zero(self):
        done = self.run_cli("--resume", self.document(owner_source_id=OWNER))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(json.loads(done.stdout)["resumable"])

    def test_a_moved_digest_answers_material(self):
        done = self.run_cli("--watch", self.document(
            current={"locator": "tracker:DEMO-1/comment/1",
                     "digest": "b" * 64}))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["status"], plan_watch.MATERIAL)
        self.assertIn("digest_moved", report["reasons"])

    def test_an_unchanged_plan_answers_unchanged(self):
        done = self.run_cli("--watch", self.document())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], plan_watch.UNCHANGED)

    def test_a_document_of_the_wrong_shape_is_one_typed_refusal(self):
        wrong = (["not", "an", "object"],
                 {"published": [], "current": {}},
                 {"published": {"locator": "x"}, "current": {}},
                 {"published": {"locator": "x", "digest": "d" * 64},
                  "current": "a plan"},
                 {"published": {"locator": "x", "digest": 7}, "current": {}})
        for document in wrong:
            with self.assertRaises((ifc.InterfaceRefused,
                                    plan_watch.PlanRefused)) as caught:
                plan_watch.classify(document)
            self.assertTrue(caught.exception.code)
            with self.assertRaises((ifc.InterfaceRefused,
                                    plan_watch.PlanRefused)) as caught:
                plan_watch.classify(document, resume_act=True)
            self.assertIn(caught.exception.code,
                          (ifc.SCHEMA_REFUSED,
                           plan_watch.PLAN_PAUSE_OWNER_ONLY))

    def test_a_document_of_the_wrong_shape_exits_one_without_a_traceback(self):
        done = self.run_cli("--watch", {"published": [],
                                        "current": {"locator": "x"}})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(done.stderr.strip(), "",
                         "a refusal, not a traceback: " + done.stderr)
        self.assertTrue(json.loads(done.stdout)["code"])

    def test_a_relative_path_runs_as_it_ships(self):
        (self.tmp / "watch.json").write_text(json.dumps(self.document()),
                                             encoding="utf-8")
        done = subprocess.run([sys.executable, str(CLI), "--watch",
                               "watch.json"], capture_output=True, text=True,
                              timeout=120, cwd=str(self.tmp))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], plan_watch.UNCHANGED)


if __name__ == "__main__":
    unittest.main()
