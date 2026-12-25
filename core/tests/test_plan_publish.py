#!/usr/bin/env python3
"""PLN-3 on S-PLN-A's fake: one write path, a base version, one dispatch gate.

What this suite pins (plan line 190; 5.1 R052; STO-6/7; the review of
f4a2b18):

  * the plan leaves through `RemoteWriter.send` (kind `plan_publish`): its
    intent row is written, a lost reply leaves an intent the retry settles
    instead of a second write, and the intent key carries the base version so
    A, B, A is three intents;
  * a publish over a home that has moved since the plan was made — or that
    holds an approved plan — is CONFLICT with nothing written (R2);
  * which plan is current is the newest `plan_current` event; A, B, A makes A
    current again and `dispatchable` follows (R1, R4);
  * `dispatchable` reads the home fresh, requires the current event's digest
    and locator, and requires `Ledger.plan_digest` to approve that digest;
  * the config decides what leaves: the gate's policy is the config's
    `data_policy`, the ticket must be in `targets` when targets are named, and
    a generated plan needs `auto_publish_generated` or the owner's recorded go.

Every database, spool and temp file is created under a temporary directory;
the environment and the working directory are left as the module found them.

Run: python -m unittest discover -s core/tests -v
"""
import copy
import dataclasses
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
import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
import plan_publish  # noqa: E402
import project_config  # noqa: E402
import remote_writes  # noqa: E402
from fake_tracker import TICKET, FakeTracker  # noqa: E402

CLI = ROOT / "core" / "plan_publish.py"
LANE = "s1/plan-publish"
APPROVED = ("## Implementation Plan\n"
            "Status: APPROVED\n"
            "1. Add the setting to the config.\n")
DRAFTED = ("## Implementation Plan\n"
           "Status: DRAFT\n"
           "1. Add the setting to the config.\n")
#: A shape the scan engine reads as a provider key. Invented, split so no
#: scanner reads this file as a credential.
HIT = "AIza" + "0123456789abcdefghijklmnopqrstuvwxy"


def valid(surfaces=("plan", "comment"), fail_closed=False, targets=(),
          auto=False):
    return {
        "schema": "bvh.project-config/v1",
        "project_id": "proj-fixture",
        "tracker": {"kind": "fixture", "url": "https://tracker.invalid",
                    "project": "DEMO",
                    "statuses": {"workable": ["CODING"], "done": ["DONE"],
                                 "held": []}},
        "code": {"host": "fixture-host", "repo": "org/name"},
        "selection": {"keys": [TICKET]},
        "plan_home": {"kind": "comment"},
        "verification": {"trusted_commands": [["python", "-m", "unittest"]],
                         "verify_timeout_s": 600,
                         "stagnation_threshold": 3,
                         "max_dispatches": 3},
        "policy": {},
        "settings": {"release_refs": []},
        "data_policy": {"scan": "secret-engine/v1",
                        "fail_closed": bool(fail_closed),
                        "publish": {"surfaces": list(surfaces),
                                    "targets": list(targets)}},
        "publish": {"auto_publish_generated": bool(auto)},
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


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnp-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "control.db"
        store = ledger_module.Ledger.create(self.db)
        store.create_ticket(store.connection(), TICKET, "A fixture ticket",
                            at="2026-12-24T00:00:00")
        incidents_migrate.import_no_source(
            store.connection(), None, actor="fixture-operator",
            source_id="owner-1", role=incidents.ROLE_OWNER,
            at="2026-12-24T00:00:00")
        store.close()
        self.store = ledger_module.Ledger.open(self.db)
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.fake = FakeTracker()
        self.fake.plans.clear()
        self.config = project_config.validate(valid())

    def publish(self, body=APPROVED, *, base_version="", config=None,
                generated=False, owner_go=None, writer=None,
                home=None):
        return plan_publish.publish(
            self.fake, self.store, TICKET, body,
            config if config is not None else self.config, lane=LANE,
            base_version=base_version, generated=generated, owner_go=owner_go,
            writer=writer, home=home,
            at="2026-12-24T02:00:00")

    def at_home(self):
        """The version the tracker gave the plan it holds: its own token."""
        return self.fake.plans[TICKET].version

    def rows(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM plans ORDER BY rowid").fetchall()]

    def current(self):
        row = self.conn.execute(
            "SELECT payload FROM events WHERE entity_type='plan_current' AND "
            "entity_id=? ORDER BY seq DESC LIMIT 1", (TICKET,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def owner_plan(self, body=APPROVED, version="v1", locator=None,
                   digest=None, author="acct-owner"):
        locator = locator or "tracker:%s/comment/9" % TICKET
        self.fake.plans[TICKET] = ifc.PlanView(
            locator=locator,
            digest=digest if digest is not None else plan_home.digest_of(body),
            version=version, body=body)
        self.fake.comments[TICKET] = [ifc.Comment(comment_id="9",
                                                  author_id=author,
                                                  at="2026-12-23T00:00:00",
                                                  body=body)]


class Publish(_Base):
    def test_a_first_publish_is_published_through_the_writer(self):
        answer = self.publish()
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)
        self.assertTrue(answer.sent)
        self.assertTrue(answer.recorded)
        (row,) = self.rows()
        self.assertEqual(row["state"], "VERIFIED")
        self.assertEqual(row["digest"], plan_home.digest_of(APPROVED))
        current = self.current()
        self.assertEqual(current["digest"], row["digest"])
        self.assertEqual(current["locator"], self.fake.plans[TICKET].locator)
        intents = self.conn.execute(
            "SELECT key, kind FROM remote_write_intents").fetchall()
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0]["kind"], "plan_publish")
        self.assertTrue(intents[0]["key"].startswith("bvh:publish-"))

    def test_a_second_publish_makes_the_new_plan_current(self):
        self.publish()
        moved = APPROVED + "2. And a new step.\n"
        answer = self.publish(moved, base_version=self.at_home())
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)
        self.assertEqual(self.current()["digest"], plan_home.digest_of(moved))
        self.assertEqual(len(self.rows()), 2)

    def test_a_b_a_makes_a_current_again(self):
        self.publish()
        self.publish(APPROVED + "2. B\n", base_version=self.at_home())
        third = self.publish(APPROVED, base_version=self.at_home())
        self.assertEqual(third.status, plan_publish.PUBLISHED, third.detail)
        self.assertEqual(self.current()["digest"],
                         plan_home.digest_of(APPROVED))
        self.assertEqual(len(self.rows()), 2, "A and B, one row each")
        keys = [row["key"] for row in self.conn.execute(
            "SELECT key FROM remote_write_intents").fetchall()]
        self.assertEqual(len(set(keys)), 3, "each publish is its own intent")

    def test_a_home_that_moved_since_the_plan_was_made_is_conflict(self):
        # the plan was made on a planless home; the owner has written one since
        self.owner_plan(body=APPROVED + "the owner's own words\n", version="v3")
        config = project_config.validate(
            valid() | {"plan_home": {"kind": "comment",
                                     "allowed_authors": ["acct-owner"]}})
        answer = self.publish(base_version="", config=config)
        self.assertEqual(answer.status, plan_publish.CONFLICT)
        self.assertFalse(answer.sent)
        self.assertIn("owner text", answer.detail)
        self.assertIn("the owner's own words", self.fake.plans[TICKET].body)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM remote_write_intents").fetchone()[0], 0)

    def test_a_base_version_that_is_no_longer_the_home_is_conflict(self):
        self.publish()                       # the home is harness-written
        before = self.at_home()
        answer = self.publish(APPROVED + "2. B\n", base_version="")
        self.assertEqual(answer.status, plan_publish.CONFLICT)
        self.assertIn("moved", answer.detail)
        self.assertEqual(self.at_home(), before,
                         "nothing was written over the home")

    def test_an_approved_plan_is_never_published_over(self):
        self.owner_plan(version="v1")
        config = project_config.validate(
            valid() | {"plan_home": {"kind": "comment",
                                     "allowed_authors": ["acct-owner"]}})
        answer = self.publish(base_version="v1", config=config)
        self.assertEqual(answer.status, plan_publish.CONFLICT)
        self.assertIn("owner text", answer.detail)
        self.assertEqual(self.fake.plans[TICKET].digest,
                         plan_home.digest_of(APPROVED))
        self.assertEqual(self.rows(), [])

    def test_a_strangers_plan_is_never_published_over(self):
        self.owner_plan(version="v1", author="acct-stranger")
        config = project_config.validate(
            valid() | {"plan_home": {"kind": "comment",
                                     "allowed_authors": ["acct-owner"]}})
        answer = self.publish(base_version="v1", config=config)
        self.assertEqual(answer.status, plan_publish.CONFLICT)
        self.assertIn("stranger text", answer.detail)

    def test_a_lost_reply_is_settled_not_written_twice(self):
        # the adapter wrote and then the reply was lost: the writer's look-up
        # finds it, so the answer is the one write, not a second one
        class LostOnce(FakeTracker):
            lost = 1

            def __init__(self):
                FakeTracker.__init__(self)
                self.calls = []

            def publish_plan(self, key, plan, expected_version, intent_key):
                self.calls.append(intent_key)
                delivery = FakeTracker.publish_plan(self, key, plan,
                                                    expected_version, intent_key)
                if LostOnce.lost:
                    LostOnce.lost -= 1
                    raise ifc.InterfaceRefused("TrackerAdapter",
                                               "publish_plan",
                                               ifc.SCHEMA_REFUSED,
                                               "the reply was lost")
                return delivery

        fake = LostOnce()
        fake.plans.clear()
        self.fake = fake
        answer = self.publish()
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)
        self.assertEqual(len(fake.calls), 1, "one write, settled from the read")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.conn.execute(
            "SELECT outcome FROM remote_write_results").fetchone()[0], "LANDED")

    def test_an_adapter_that_adds_its_own_note_is_known_by_the_bytes_it_posts(
            self):
        class Notes(FakeTracker):
            @staticmethod
            def plan_body(key, plan):
                return "plan: %s %s\n%s" % (key, plan.digest, plan.body)

            def lookup_by_key(self, intent_key):
                found = FakeTracker.lookup_by_key(self, intent_key)
                posted = remote_writes.body_with_key(
                    self.plan_body(TICKET, self.plans[TICKET]), intent_key)
                return dataclasses.replace(
                    found, body_hash=remote_writes.body_hash(posted))

        fake = Notes()
        fake.plans.clear()
        self.fake = fake
        answer = self.publish()
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)
        self.assertEqual(self.conn.execute(
            "SELECT outcome FROM remote_write_results").fetchone()[0], "LANDED")

    def test_an_intent_left_open_is_found_by_its_text_and_settled(self):
        class Dark(FakeTracker):
            dark = True

            def lookup_by_key(self, intent_key):
                if self.dark:
                    raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                               ifc.ADAPTER_UNKNOWN, intent_key)
                return FakeTracker.lookup_by_key(self, intent_key)

        self.fake = Dark()
        self.fake.plans.clear()
        first = self.publish()
        self.assertEqual(first.status, plan_publish.UNVERIFIED)
        self.assertEqual(
            len(plan_home.open_publish_intents(self.conn, TICKET, APPROVED)), 1)
        self.assertEqual(
            plan_home.open_publish_intents(self.conn, TICKET, "other\n"), [])
        self.fake.dark = False
        again = self.publish()
        self.assertEqual(again.status, plan_publish.PUBLISHED, again.detail)
        self.assertEqual(plan_home.open_publish_intents(self.conn, TICKET), [])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM remote_write_intents").fetchone()[0], 1)

    def test_a_tracker_that_keeps_the_old_text_is_not_published(self):
        class Keeps(FakeTracker):
            def publish_plan(self, key, plan, expected_version, intent_key):
                FakeTracker.publish_plan(self, key, plan, expected_version,
                                         intent_key)
                self.plans[key] = ifc.PlanView("x", "y" * 64, "v1",
                                               "another text\n")
                return ifc.Delivery("read_back", key=intent_key, read_back="x")

        fake = Keeps()
        fake.plans.clear()
        self.fake = fake
        answer = self.publish()
        self.assertEqual(answer.status, plan_publish.UNVERIFIED)
        self.assertIn("another text", answer.detail)
        self.assertEqual(self.rows(), [])


class Readback(_Base):
    def test_a_read_back_without_a_locator_is_not_published(self):
        class NoLocator(FakeTracker):
            def publish_plan(self, key, plan, expected_version, intent_key):
                delivery = FakeTracker.publish_plan(self, key, plan,
                                                    expected_version, intent_key)
                self.plans[key] = ifc.PlanView("", plan.digest, plan.version,
                                               plan.body)
                return delivery

        fake = NoLocator()
        fake.plans.clear()
        self.fake = fake
        answer = self.publish()
        self.assertEqual(answer.status, plan_publish.UNVERIFIED, answer.detail)
        self.assertEqual(self.rows(), [])

    def test_a_delivery_that_names_another_object_is_not_published(self):
        class Moved(FakeTracker):
            def validate_delivery(self, key, expected):
                raise ifc.InterfaceRefused("TrackerAdapter", "validate_delivery",
                                           ifc.ADAPTER_UNKNOWN, key)

        fake = Moved()
        fake.plans.clear()
        self.fake = fake
        answer = self.publish()
        self.assertEqual(answer.status, plan_publish.UNVERIFIED, answer.detail)
        self.assertIn("does not name", answer.detail)
        self.assertEqual(self.rows(), [])

    def test_a_half_view_before_the_write_is_refused(self):
        self.fake.plans[TICKET] = ifc.PlanView("tracker:%s/comment/9" % TICKET,
                                               "", "v1", None)
        with self.assertRaises(plan_home.PlanRefused) as caught:
            self.publish()
        self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM remote_write_intents").fetchone()[0], 0)
        self.assertEqual(self.rows(), [])


class Config(_Base):
    def test_fail_closed_blocks_a_key_shaped_plan(self):
        config = project_config.validate(valid(fail_closed=True))
        body = APPROVED + "a note: " + HIT + "\n"
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            self.publish(body=body, config=config)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.fake.plans, {})

    def test_a_permissive_policy_publishes_the_same_plan(self):
        # the clean twin: the same text under a policy that permits it
        config = project_config.validate(valid(fail_closed=False))
        body = APPROVED + "a note: " + HIT + "\n"
        answer = self.publish(body=body, config=config)
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)

    def test_a_destination_outside_targets_is_refused(self):
        config = project_config.validate(valid(targets=("PROJ-9",)))
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            self.publish(config=config)
        self.assertIn("PROJ-9", caught.exception.detail)
        self.assertEqual(self.fake.plans, {})

    def test_a_named_target_publishes(self):
        config = project_config.validate(valid(targets=(TICKET,)))
        answer = self.publish(config=config)
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)

    def test_a_generated_plan_needs_the_switch_or_the_owners_go(self):
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            self.publish(body=DRAFTED, generated=True)
        self.assertIn("auto_publish_generated", caught.exception.detail)
        self.assertEqual(self.fake.plans, {})
        allowed = project_config.validate(valid(auto=True) | {
            "publish": {"auto_publish_generated": True,
                        "credential_profile": "plan-publisher"}})
        answer = self.publish(body=DRAFTED, generated=True, config=allowed)
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)

    def test_a_generated_plan_with_the_owners_go_publishes(self):
        grant_register.AuthorityRegister(self.store).record_ruling(
            ifc.Ruling(ruling_id="RU-1", kind="owner_rule",
                       text=plan_home.owner_line(TICKET,
                                                 plan_home.digest_of(DRAFTED)),
                       text_hash="h" * 64,
                       source_id="github:comment:7", author_kind="owner"))
        answer = self.publish(body=DRAFTED, generated=True,
                              owner_go="github:comment:7")
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)

    def test_an_older_ruling_is_not_the_go_for_a_generated_plan(self):
        grant_register.AuthorityRegister(self.store).record_ruling(
            ifc.Ruling(ruling_id="RU-1", kind="owner_rule",
                       text="an older word about something else",
                       text_hash="h" * 64,
                       source_id="github:comment:1", author_kind="owner"))
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            self.publish(body=DRAFTED, generated=True,
                         owner_go="github:comment:1")
        self.assertIn("PLAN", caught.exception.detail)
        self.assertEqual(self.fake.plans, {})

    def test_a_wrong_shaped_config_is_one_typed_refusal(self):
        for config in ({}, {"data_policy": None},
                       {"data_policy": {"scan": "x", "fail_closed": True},
                        "schema": "bvh.project-config/v1"}):
            with self.assertRaises(plan_publish.PlanRefused) as caught:
                self.publish(config=config)
            self.assertEqual(caught.exception.code,
                             plan_publish.PLAN_PUBLISH_REFUSED)


class Dispatch(_Base):
    def test_a_published_plan_with_a_pass_is_dispatchable(self):
        answer = self.publish()
        # the council's PASS for exactly this artifact is what approves it
        self.store.record_plan_round(self.conn, "RND-1", answer.plan_id, 1,
                                     answer.digest, "PASS", 2,
                                     at="2026-12-24T03:00:00")
        found = plan_publish.dispatchable(self.conn, self.fake, TICKET)
        self.assertEqual(found.digest, answer.digest)

    def test_a_plan_without_a_current_event_is_not_dispatchable(self):
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            plan_publish.dispatchable(self.conn, self.fake, TICKET)
        self.assertEqual(caught.exception.code,
                         plan_publish.PLAN_PUBLISH_REFUSED)

    def test_a_home_that_moved_after_the_read_back_is_not_dispatchable(self):
        self.publish()
        moved = APPROVED + "2. The owner edited it.\n"
        self.fake.plans[TICKET] = ifc.PlanView(
            self.fake.plans[TICKET].locator, plan_home.digest_of(moved), "v2",
            moved)
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            plan_publish.dispatchable(self.conn, self.fake, TICKET)
        self.assertIn("moved", caught.exception.detail)

    def test_a_drafted_plan_without_a_pass_is_not_dispatchable(self):
        self.publish(body=DRAFTED)
        with self.assertRaises(plan_publish.PlanRefused) as caught:
            plan_publish.dispatchable(self.conn, self.fake, TICKET)
        self.assertIn("not approved this digest", caught.exception.detail)

    def test_an_owner_plan_with_a_known_author_is_dispatchable(self):
        self.owner_plan()
        plan_home.existing_or_draft(
            self.fake, self.store, self.conn, TICKET,
            {"kind": "comment", "allowed_authors": ["acct-owner"]})
        found = plan_publish.dispatchable(self.conn, self.fake, TICKET)
        self.assertEqual(found.digest, plan_home.digest_of(APPROVED))

    def test_a_strangers_plan_is_never_adopted_nor_dispatchable(self):
        self.owner_plan(author="acct-stranger")
        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(
                self.fake, self.store, self.conn, TICKET,
                {"kind": "comment", "allowed_authors": ["acct-owner"]})
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)
        with self.assertRaises(plan_publish.PlanRefused):
            plan_publish.dispatchable(self.conn, self.fake, TICKET)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnp-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, flag, document, relative=False):
        path = self.tmp / "publish.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        cwd = str(self.tmp) if relative else str(ROOT)
        return subprocess.run([sys.executable, str(CLI), flag,
                               "publish.json" if relative else str(path)],
                              capture_output=True, text=True, timeout=180,
                              cwd=cwd)

    def document(self, **extra):
        body = {"config": valid(), "ticket": {"key": TICKET},
                "plan": {"body": APPROVED, "version": ""}, "base_version": "",
                "lane": "s1/seed"}
        body.update(extra)
        return body

    def test_a_closed_surface_exits_one_with_its_code(self):
        done = self.run_cli("--publish",
                            self.document(config=valid(surfaces=("comment",))))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"],
                         plan_publish.PLAN_PUBLISH_REFUSED)

    def test_a_publish_through_the_shipped_entry_point_exits_zero(self):
        # the registry's clean twin: the real publish, through the writer
        done = self.run_cli("--publish", self.document(), relative=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["status"], plan_publish.PUBLISHED)
        self.assertTrue(report["recorded"])

    def test_a_dispatch_answers_the_plan(self):
        # a store with no current plan: the real dispatch gate refuses
        document = self.document()
        document.pop("base_version")
        document.pop("plan")
        done = self.run_cli("--dispatch", document)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"],
                         plan_publish.PLAN_PUBLISH_REFUSED)

    def test_a_wrong_shape_is_one_typed_refusal(self):
        for document in (["not", "an", "object"],
                         {"config": [], "ticket": {"key": TICKET}},
                         {"config": valid(), "ticket": "PROJ-1",
                          "plan": {"body": APPROVED}},
                         {"config": valid(), "ticket": {"key": TICKET},
                          "plan": {"body": 7}}):
            with self.assertRaises((ifc.InterfaceRefused,
                                    plan_publish.PlanRefused)) as caught:
                plan_publish.classify(document)
            self.assertTrue(caught.exception.code)
        done = self.run_cli("--publish", {"config": [], "ticket": {"key": TICKET}})
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stderr.strip(), "")


if __name__ == "__main__":
    unittest.main()
