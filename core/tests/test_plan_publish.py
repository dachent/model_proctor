#!/usr/bin/env python3
"""PLN-3: publish over the tracker's own version, read back, then record.

What this suite pins (plan line 190, PLN-3; 5.1 R052; STO-6/STO-7 I14, Q3):

  * a plan counts as published only after the gate wrote it **and** a fresh
    read-back is the same text (one normalisation for CRLF and LF, applied
    once). A tracker that reports "written" and keeps the old text is not
    published (D3) — the `Delivery` state is not evidence, the read is;
  * the publish goes over the version that was read, and a publish that loses
    the race loses no content and makes no false publish: the loser's body is
    returned intact, the tracker's text is untouched and no ledger row claims
    a publish;
  * an adapter that ignores `expected_version` is still caught, by the
    read-back leg;
  * a plan without a verified read-back is not dispatchable: `require_published`
    reads the ledger, and a DRAFT row is not a plan (row 2 of the step);
  * every write passes `OutboundGate.gated_tracker`: a bare adapter is refused
    at the bind, an unwired lane is refused with the wire named, and the same
    plan is blocked under a fail-closed `data_policy` and published under one
    that permits it — the clean twin that tells a refusal from a broken gate;
  * the project's `data_policy` must open the `plan` surface, and the plan's
    own shapes (`outbound_shape.shape_hit`) are refused before any write.

The adapter here is a local fake (`FakeTracker`): S-PLN-A's shared fakes were
not on the branch when this lane was cut, and the lane report says so.

Every database, spool and temp file is created under a temporary directory; the
environment and the working directory are left as the module found them.

Run: python -m unittest discover -s core/tests -v
"""
import copy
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

import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate as gate_mod  # noqa: E402
import plan_home  # noqa: E402
import plan_publish  # noqa: E402
import project_config  # noqa: E402

CLI = ROOT / "core" / "plan_publish.py"
LANE = "s1/plan-publish"
APPROVED = ("## Implementation Plan\n"
            "Status: APPROVED\n"
            "1. Add the setting to the config.\n")
FAIL_CLOSED = {"scan": "secret-engine/v1", "fail_closed": True}
PERMISSIVE = {"scan": "secret-engine/v1", "fail_closed": False}
#: A shape the engine reads as a provider key. Invented, not a credential.
HIT = "sk-" + "0123456789abcdefghijklmnopqrst"
#: A shape only the scan engine's own rules carry (not the shape layer's), so
#: the gate's leg can be shown on its own. Invented, split so no scanner reads
#: the fixture file as a credential.
ENGINE_HIT = "AIza" + "0123456789abcdefghijklmnopqrstuvwxy"


def valid(surfaces=("plan", "comment")):
    return {
        "schema": "bvh.project-config/v1",
        "project_id": "proj-fixture",
        "tracker": {"kind": "fixture-tracker", "url": "https://tracker.invalid",
                    "project": "DEMO"},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": ["DEMO-1"]},
        "plan_home": {"kind": "comment"},
        "verification": {"trusted_commands": [["python", "-m", "unittest"]],
                         "verify_timeout_s": 600,
                         "stagnation_threshold": 3,
                         "max_dispatches": 3},
        "policy": {"merge": "owner"},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": True,
                        "publish": {"surfaces": list(surfaces)}},
    }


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


def plan(body=APPROVED, version="v1", locator="tracker:DEMO-1/comment/1",
         digest=None):
    return ifc.PlanView(locator=locator, version=version,
                        digest=digest if digest is not None
                        else plan_home.digest_of(body), body=body)


class FakeTracker(object):
    """A plan home with versions: a stale read, a conflict, a kept old text.

    A home with no plan answers the lead's ruling with an empty `PlanView`
    whose `version` is what a first publish takes as `expected_version`; a
    refusal (`raises=`) means "not known" and nothing may be written over it.
    """

    def __init__(self, held=None, version=None, keeps_old=False,
                 ignores_version=False, states_digest=None, renders=None,
                 raises=None, first_version="", fail_read_after_write=False):
        self.held = held
        self.first_version = first_version
        self.version = version if version is not None else (
            held.version if held is not None else first_version)
        self.keeps_old = keeps_old
        self.ignores_version = ignores_version
        self.states_digest = states_digest
        self.renders = renders
        self.raises = raises
        self.fail_read_after_write = fail_read_after_write
        self.lost_replies = 1 if fail_read_after_write else 0
        self._just_wrote = False
        self.writes = []
        self.stale_view = None

    def read_plan(self, key):
        if self.raises is not None:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       self.raises, "refused")
        if self._just_wrote and self.lost_replies:
            self._just_wrote = False
            self.lost_replies -= 1
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       ifc.ADAPTER_UNKNOWN, "the reply was lost")
        if self.stale_view is not None:
            view, self.stale_view = self.stale_view, None
            return view
        if self.held is None:
            return ifc.PlanView(locator="", digest="",
                                version=self.first_version, body=None)
        return self.held

    def publish_plan(self, key, incoming, expected_version, intent_key):
        self.writes.append({"key": key, "plan": incoming,
                            "expected_version": expected_version,
                            "intent_key": intent_key})
        if not self.ignores_version and expected_version != self.version:
            raise ifc.InterfaceRefused("TrackerAdapter", "publish_plan",
                                       ifc.VERSION_CONFLICT,
                                       "the tracker is at %r" % self.version)
        if self.keeps_old:
            return ifc.Delivery("written", key=intent_key, remote_id="c-1")
        body = incoming.body
        rendered = self.renders(body) if self.renders else body
        self.version = incoming.version
        self.held = ifc.PlanView(
            locator="tracker:%s/comment/9" % key,
            digest=self.states_digest or incoming.digest,
            version=self.version, body=rendered)
        self._just_wrote = True
        return ifc.Delivery("written", key=intent_key, remote_id="c-9")

    def validate_delivery(self, key, expected):
        return expected


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnp-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = ledger_module.Ledger.create(self.tmp / "control.db")
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.store.create_ticket(self.conn, "DEMO-1", "A fixture ticket",
                                 at="2026-12-24T00:00:00")
        incidents_migrate.import_no_source(
            self.conn, None, actor="fixture-operator", source_id="owner-1",
            role=incidents.ROLE_OWNER, at="2026-12-24T00:00:00")
        self.home = {"kind": "comment"}
        self.config = project_config.validate(valid())
        self.gate = gate_mod.OutboundGate(conn=self.conn, lane=LANE,
                                          policy=PERMISSIVE)

    def gate_with(self, policy=None, lane=LANE):
        return gate_mod.OutboundGate(conn=self.conn, lane=lane,
                                     policy=policy if policy is not None
                                     else PERMISSIVE)

    def publish(self, tracker, body=APPROVED, gate=None, config=None,
                version=None):
        return plan_publish.publish(
            gate if gate is not None else self.gate, tracker, self.store,
            self.conn, "DEMO-1", body,
            config if config is not None else self.config,
            version=version, at="2026-12-24T02:00:00")

    def rows(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM plans ORDER BY rowid").fetchall()]


class Publish(_Base):
    def test_a_published_plan_is_read_back_and_recorded(self):
        tracker = FakeTracker()
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.PUBLISHED)
        self.assertEqual(len(tracker.writes), 1)
        write = tracker.writes[0]
        self.assertEqual(write["expected_version"], "")
        self.assertEqual(write["plan"].version, "v1")
        self.assertEqual(write["plan"].digest, plan_home.digest_of(APPROVED))
        (row,) = self.rows()
        self.assertEqual(row["state"], "VERIFIED")
        self.assertEqual(row["locator"], "tracker:DEMO-1/comment/9")
        self.assertEqual(row["digest"], answer.digest)
        self.assertTrue(answer.recorded)
        self.assertEqual(answer.plan_id, row["id"])

    def test_a_second_publish_of_the_same_text_records_nothing_new(self):
        tracker = FakeTracker()
        first = self.publish(tracker)
        self.assertEqual(first.status, plan_publish.PUBLISHED)
        again = self.publish(tracker)
        self.assertEqual(again.status, plan_publish.PUBLISHED)
        self.assertFalse(again.recorded)
        self.assertEqual(len(self.rows()), 1)

    def test_a_version_outside_the_simple_scheme_is_refused(self):
        tracker = FakeTracker(held=plan(version="abc"), version="abc")
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            self.publish(tracker)
        self.assertEqual(caught.exception.code,
                         plan_publish.PLAN_PUBLISH_REFUSED)
        self.assertIn("abc", caught.exception.detail)
        self.assertEqual(tracker.writes, [])

    def test_the_first_publish_takes_the_version_the_empty_view_names(self):
        tracker = FakeTracker(first_version="v7")
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.PUBLISHED)
        write = tracker.writes[0]
        self.assertEqual(write["expected_version"], "v7")
        self.assertEqual(write["plan"].version, "v8")

    def test_a_refused_read_is_not_published(self):
        for code in (ifc.ADAPTER_REFUSED, ifc.ADAPTER_UNKNOWN):
            tracker = FakeTracker(raises=code)
            with self.assertRaises(plan_publish.PlanRefused) as caught:
                self.publish(tracker)
            self.assertEqual(caught.exception.code,
                             plan_publish.PLAN_PUBLISH_REFUSED)
            self.assertIn(code, caught.exception.detail)
            self.assertEqual(tracker.writes, [])
        self.assertEqual(self.rows(), [])

    def test_a_named_version_is_used(self):
        tracker = FakeTracker(held=plan(version="rev-7"), version="rev-7")
        answer = self.publish(tracker, version="rev-8")
        self.assertEqual(answer.status, plan_publish.PUBLISHED)
        self.assertEqual(tracker.writes[0]["plan"].version, "rev-8")


class Readback(_Base):
    def test_a_tracker_that_keeps_the_old_text_is_not_published(self):
        tracker = FakeTracker(held=plan(body=APPROVED + "old\n"), version="v1",
                              keeps_old=True)
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.UNVERIFIED)
        self.assertIn("kept another text", answer.detail)
        self.assertEqual(self.rows(), [])
        self.assertFalse(answer.recorded)

    def test_a_crlf_read_back_is_the_same_plan(self):
        tracker = FakeTracker(renders=lambda text: text.replace("\n", "\r\n"))
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.PUBLISHED)
        (row,) = self.rows()
        self.assertEqual(row["state"], "VERIFIED")

    def test_a_different_text_is_not_published(self):
        tracker = FakeTracker(renders=lambda text: text + "and more\n")
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.UNVERIFIED)
        self.assertEqual(self.rows(), [])

    def test_a_read_back_with_no_digest_is_not_published(self):
        tracker = FakeTracker(states_digest=" ")
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.UNVERIFIED)
        self.assertEqual(self.rows(), [])


class Race(_Base):
    def test_a_publish_over_a_moved_version_loses_nothing(self):
        # the read gave v1; the tracker has moved to v2 since
        stale = plan(body=APPROVED + "v1 text\n", version="v1")
        tracker = FakeTracker(held=plan(body=APPROVED + "v2 text\n",
                                        version="v2"), version="v2")
        tracker.stale_view = stale
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.CONFLICT)
        self.assertEqual(answer.body, APPROVED)
        self.assertIn("version", answer.detail)
        self.assertEqual(tracker.held.version, "v2")
        self.assertIn("v2 text", tracker.held.body)
        self.assertEqual(tracker.writes[0]["expected_version"], "v1")
        self.assertEqual(self.rows(), [])
        self.assertFalse(answer.recorded)

    def test_an_adapter_that_ignores_the_version_is_caught_by_the_digest(self):
        stale = plan(body=APPROVED, version="v1")
        tracker = FakeTracker(held=plan(body=APPROVED + "someone else\n",
                                        version="v2"), version="v2")
        tracker.stale_view = stale
        tracker.ignores_version = True
        tracker.keeps_old = True
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.UNVERIFIED)
        self.assertEqual(self.rows(), [])


class Dispatch(_Base):
    def test_a_plan_without_a_read_back_is_not_dispatchable(self):
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            plan_publish.require_published(self.conn, "DEMO-1")
        self.assertEqual(caught.exception.code,
                         plan_publish.PLAN_PUBLISH_REFUSED)

    def test_a_draft_row_is_not_a_published_plan(self):
        body = "## Implementation Plan\nStatus: DRAFT\n1. x\n"
        plan_home.drafted(self.store, self.conn, "DEMO-1", body, self.home,
                          at="2026-12-24T01:00:00")
        with self.assertRaises(plan_publish.PlanRefused):
            plan_publish.require_published(self.conn, "DEMO-1")

    def test_a_published_plan_is_dispatchable_by_its_digest(self):
        tracker = FakeTracker()
        answer = self.publish(tracker)
        row = plan_publish.require_published(self.conn, "DEMO-1",
                                             answer.digest)
        self.assertEqual(row["digest"], answer.digest)
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            plan_publish.require_published(self.conn, "DEMO-1", "0" * 64)
        self.assertIn("digest", caught.exception.detail)

    def test_a_drafted_plan_is_advanced_in_place_by_its_publish(self):
        made = plan_home.drafted(self.store, self.conn, "DEMO-1", APPROVED,
                                 self.home, at="2026-12-24T01:00:00")
        tracker = FakeTracker()
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.PUBLISHED)
        self.assertEqual(answer.plan_id, made["plan_id"])
        (row,) = self.rows()
        self.assertEqual(row["state"], "VERIFIED")
        self.assertEqual(row["locator"], "tracker:DEMO-1/comment/9")
        self.assertEqual(row["digest"], made["digest"])

    def test_a_platform_digest_that_differs_supersedes_the_draft(self):
        plan_home.drafted(self.store, self.conn, "DEMO-1", APPROVED,
                          self.home, at="2026-12-24T01:00:00")
        tracker = FakeTracker(states_digest="9" * 64)
        answer = self.publish(tracker)
        self.assertEqual(answer.status, plan_publish.PUBLISHED)
        states = sorted(row["state"] for row in self.rows())
        self.assertEqual(states, ["SUPERSEDED", "VERIFIED"])
        self.assertEqual(answer.digest, "9" * 64)


class Gate(_Base):
    def test_the_refusal_names_the_missing_wire(self):
        unwired = self.gate_with(lane=None)
        tracker = FakeTracker()
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.publish(tracker, gate=unwired)
        self.assertEqual(caught.exception.code, gate_mod.GATE_UNWIRED)
        self.assertIn("no lane", caught.exception.reason)
        self.assertEqual(tracker.writes, [])
        twin = self.publish(FakeTracker())
        self.assertEqual(twin.status, plan_publish.PUBLISHED)

    def test_fail_closed_blocks_and_permissive_passes(self):
        body = APPROVED + "a note: " + ENGINE_HIT + "\n"
        tracker = FakeTracker()
        blocked = self.gate_with(policy=FAIL_CLOSED)
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.publish(tracker, body=body, gate=blocked)
        self.assertEqual(caught.exception.code, gate_mod.POLICY_REFUSED)
        self.assertEqual(tracker.writes, [])
        allowed = self.gate_with(policy=PERMISSIVE)
        answer = self.publish(tracker, body=body, gate=allowed)
        self.assertEqual(answer.status, plan_publish.PUBLISHED)

    def test_a_bare_adapter_is_refused_at_the_bind(self):
        with self.assertRaises(gate_mod.OutboundGateRefused) as caught:
            self.gate.gated_tracker(None)
        self.assertEqual(caught.exception.code, gate_mod.GATE_UNWIRED)


class Lost(_Base):
    def test_a_lost_reply_is_one_plan_not_two(self):
        tracker = FakeTracker(fail_read_after_write=True)
        first = self.publish(tracker)
        self.assertEqual(first.status, plan_publish.UNVERIFIED)
        self.assertIn("could not be read back", first.detail)
        self.assertEqual(self.rows(), [])
        second = self.publish(tracker)
        self.assertEqual(second.status, plan_publish.PUBLISHED)
        self.assertEqual(len(self.rows()), 1,
                         "the retry after a lost reply records one plan")

    def test_an_empty_body_is_refused(self):
        for body in ("", "   \n", None, 7):
            with self.assertRaises(plan_publish.PlanRefused) as caught:
                self.publish(FakeTracker(), body=body)
            self.assertEqual(caught.exception.code,
                             plan_publish.PLAN_PUBLISH_REFUSED)

    def test_a_ticket_with_no_key_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            plan_publish.publish(self.gate, FakeTracker(), self.store, self.conn,
                                 "  ", APPROVED, self.config)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Policy(_Base):
    def test_a_surface_the_project_does_not_open_is_refused(self):
        config = project_config.validate(valid(surfaces=("comment",)))
        tracker = FakeTracker()
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            self.publish(tracker, config=config)
        self.assertEqual(caught.exception.code,
                         plan_publish.PLAN_PUBLISH_REFUSED)
        self.assertIn("plan", caught.exception.detail)
        self.assertEqual(tracker.writes, [])

    def test_a_plan_shape_is_refused_before_the_write(self):
        body = APPROVED + "patient_name: A Fixture Person\n"
        tracker = FakeTracker()
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            self.publish(tracker, body=body)
        self.assertEqual(caught.exception.code,
                         plan_publish.PLAN_PUBLISH_REFUSED)
        self.assertIn("PATIENT", caught.exception.detail)
        self.assertEqual(tracker.writes, [])


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnp-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, document):
        path = self.tmp / "publish.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--plan", str(path)],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(ROOT))

    def document(self, surfaces=("plan",), body=APPROVED):
        return {"config": valid(surfaces=surfaces),
                "ticket": {"key": "DEMO-1"},
                "plan": {"locator": "tracker:DEMO-1/comment/1",
                         "version": "v1", "body": body}}

    def test_a_closed_surface_exits_one_with_its_code(self):
        done = self.run_cli(self.document(surfaces=("comment",)))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"],
                         plan_publish.PLAN_PUBLISH_REFUSED)

    def test_an_open_surface_exits_zero(self):
        done = self.run_cli(self.document())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertTrue(report["ok"])
        self.assertTrue(report["publishable"])

    def test_a_document_of_the_wrong_shape_is_one_typed_refusal(self):
        wrong = (["not", "an", "object"],
                 {"config": [], "ticket": {"key": "DEMO-1"}},
                 {"config": valid(), "ticket": "DEMO-1",
                  "plan": {"body": APPROVED}},
                 {"config": valid(), "ticket": {"key": "DEMO-1"}, "plan": []},
                 {"config": valid(), "ticket": {"key": "DEMO-1"},
                  "plan": {"body": 7}})
        for document in wrong:
            with self.assertRaises((ifc.InterfaceRefused,
                                    plan_publish.PlanRefused)) as caught:
                plan_publish.classify(document)
            self.assertTrue(caught.exception.code)

    def test_a_document_of_the_wrong_shape_exits_one_without_a_traceback(self):
        done = self.run_cli({"config": [], "ticket": {"key": "DEMO-1"}})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(done.stderr.strip(), "",
                         "a refusal, not a traceback: " + done.stderr)
        self.assertTrue(json.loads(done.stdout)["code"])

    def test_a_relative_path_runs_as_it_ships(self):
        (self.tmp / "publish.json").write_text(json.dumps(self.document()),
                                               encoding="utf-8")
        done = subprocess.run([sys.executable, str(CLI), "--plan",
                               "publish.json"], capture_output=True, text=True,
                              timeout=120, cwd=str(self.tmp))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["version"], "v2",
                         "the plan as it stands is v1, so this publish is v2")


if __name__ == "__main__":
    unittest.main()
