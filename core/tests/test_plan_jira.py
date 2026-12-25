#!/usr/bin/env python3
"""The plan over the real Jira adapter, on SceneTransport (J1-J4).

No fake: `packages/arguspilot/jira_adapter.py` over its own `SceneTransport`.
Every scene has its positive path — a refusal alone would prove nothing.

What this suite pins:

  * **J1** the digest is the one computed from the text that stands there; a
    note stating another digest (a comment edited after its approval) is a typed
    refusal, and `dispatchable` never lets an edited text run;
  * **J2** the text round trips in one documented form, so a publish over the
    real home is `published` and a second publish is too;
  * **J3** an owner's hand-written plan is seen before a plan of ours and after
    it (the newest plan wins), and the planner does not draft over an owner's;
  * **J4** publish, second publish, A-B-A, a lost reply, a kill after the write,
    an edited comment and an owner's comment — each through `publish` and again
    through the plan tick (`plan_home.existing_or_draft`).

Run: python -m unittest discover -s core/tests -v
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "packages" / "arguspilot"))
sys.path.insert(0, str(ROOT / "core" / "tests"))

import incidents  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import jira_adapter  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
import plan_publish  # noqa: E402
import project_config  # noqa: E402
import remote_writes  # noqa: E402

TICKET = "PROJ-1"
APPROVED = ("## Implementation Plan\n"
            "Status: APPROVED\n"
            "1. Add the setting to the config.\n")
SECOND = APPROVED + "2. And a second step.\n"
OWNER_TEXT = ("## Implementation Plan\n"
              "Status: APPROVED\n"
              "1. The owner's own words.\n")


def config(surfaces=("plan", "comment")):
    return {
        "schema": "bvh.project-config/v1", "project_id": "proj-jira",
        "tracker": {"kind": "jira", "url": "https://tracker.invalid",
                    "project": "PROJ",
                    "statuses": {"workable": ["CODING"], "done": ["DONE"],
                                 "held": []}},
        "code": {"host": "fixture-host", "repo": "org/jira"},
        "selection": {"keys": [TICKET]},
        "plan_home": {"kind": "comment", "allowed_authors": ["acct-owner"]},
        "verification": {"trusted_commands": [["python", "-m", "unittest"]],
                         "verify_timeout_s": 600, "stagnation_threshold": 3,
                         "max_dispatches": 3},
        "settings": {"release_refs": []},
        "policy": {},
        "data_policy": {"scan": "secret-engine/v1", "fail_closed": False,
                        "publish": {"surfaces": list(surfaces),
                                    "targets": []}},
        "publish": {"auto_publish_generated": True,
                    "credential_profile": "plan-publisher"},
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
        self.tmp = Path(tempfile.mkdtemp(prefix="plnj-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "control.db"
        store = ledger_module.Ledger.create(self.db)
        store.connection().execute("PRAGMA journal_mode=MEMORY")
        store.create_ticket(store.connection(), TICKET, "a jira ticket",
                            at="2026-12-25T00:00:00")
        incidents_migrate.import_no_source(
            store.connection(), None, actor="jira-test", source_id="owner-1",
            role=incidents.ROLE_OWNER)
        store.close()
        self.store = ledger_module.Ledger.open(self.db)
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.conn.execute("PRAGMA synchronous=OFF")
        self.config = project_config.validate(config())
        self.scene = {"key": TICKET, "state": "CODING", "revision": 1,
                      "fields": {}, "links": [], "comments": []}
        self.transport = jira_adapter.SceneTransport(self.scene)
        # the adapter takes an injected transport only in its own selftest mode
        os.environ[jira_adapter.selftest_gate.ENV] = \
            jira_adapter.selftest_token()
        self.addCleanup(os.environ.pop, jira_adapter.selftest_gate.ENV, None)
        self.adapter = jira_adapter.JiraTrackerAdapter(transport=self.transport)
        self.writer = remote_writes.RemoteWriter(
            str(self.db), lane="s1/jira", policy=self.config["data_policy"],
            repo=self.config["code"]["repo"])
        self.addCleanup(self.writer.close)
        self.writer._conn.execute("PRAGMA synchronous=OFF")

    def publish(self, body, base_version=None, **extra):
        if base_version is None:
            base_version = self.adapter.read_plan(TICKET).version
        return plan_publish.publish(
            self.adapter, self.store, TICKET, body, self.config,
            lane="s1/jira", base_version=base_version, writer=self.writer,
            at="2026-12-25T01:00:00", **extra)

    def tick(self):
        try:
            return plan_home.existing_or_draft(
                self.adapter, self.store, self.conn, TICKET,
                self.config["plan_home"], config=self.config, lane="s1/jira",
                at="2026-12-25T01:10:00")
        except plan_home.PlanRefused as exc:
            return exc

    def owner_comment(self, body):
        row = {"id": "o-%d" % (len(self.scene["comments"]) + 1),
               "author": {"accountId": "acct-owner"},
               "created": "2026-12-25T00:30:00", "body": body}
        self.scene["comments"].append(row)
        return row

    def edit_last_comment(self, old, new):
        row = self.scene["comments"][-1]
        row["body"] = row["body"].replace(old, new)
        return row


class Digest(_Base):
    def test_j1_an_edited_comment_is_a_text_nobody_approved(self):
        answer = self.publish(APPROVED)
        self.assertEqual(answer.status, plan_publish.PUBLISHED, answer.detail)
        was = self.adapter.read_plan(TICKET).digest
        self.edit_last_comment("Add the setting", "DELETE EVERYTHING")
        view = self.adapter.read_plan(TICKET)
        self.assertIn("DELETE EVERYTHING", view.body)
        self.assertEqual(view.digest, plan_home.digest_of(view.body))
        self.assertNotEqual(view.digest, was)
        # nothing of ours is written over it
        self.assertEqual(self.publish(SECOND).status, plan_publish.CONFLICT)
        # and the dispatch gate does not let the edited text run
        self.store.record_plan_round(self.conn, "RND-1", answer.plan_id, 1,
                                     was, "PASS", 2,
                                     at="2026-12-25T01:20:00")
        with self.assertRaises(plan_publish.PlanRefused):
            plan_publish.dispatchable(self.conn, self.adapter, TICKET,
                                      store=self.store)

    def test_j2_a_publish_round_trips_and_a_second_publish_is_published(self):
        first = self.publish(APPROVED)
        self.assertEqual(first.status, plan_publish.PUBLISHED, first.detail)
        view = self.adapter.read_plan(TICKET)
        self.assertTrue(plan_home.same_text(view.body, APPROVED))
        self.assertEqual(view.digest, plan_home.digest_of(APPROVED))
        second = self.publish(SECOND, base_version=view.version)
        self.assertEqual(second.status, plan_publish.PUBLISHED, second.detail)
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(SECOND))

    def test_an_emptied_plan_comment_is_not_dispatched(self):
        answer = self.publish(APPROVED)
        self.store.record_plan_round(self.conn, "RND-1", answer.plan_id, 1,
                                     answer.digest, "PASS", 2,
                                     at="2026-12-25T01:20:00")
        plan_publish.dispatchable(self.conn, self.adapter, TICKET,
                                  store=self.store)     # the honest twin
        row = self.scene["comments"][0]
        lines = row["body"].splitlines(True)
        row["body"] = lines[0] + lines[-1]
        self.assertEqual(self.adapter.read_plan(TICKET).body, "")
        with self.assertRaises(plan_publish.PlanRefused):
            plan_publish.dispatchable(self.conn, self.adapter, TICKET,
                                      store=self.store)

    def test_an_edited_older_plan_does_not_block_the_newest(self):
        self.publish(APPROVED)
        self.publish(SECOND)
        row = self.scene["comments"][0]
        row["body"] = row["body"].replace("Add the setting", "a typo")
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(SECOND))
        self.assertEqual(self.publish(APPROVED).status, plan_publish.PUBLISHED)

    def test_every_kind_of_line_break_round_trips(self):
        for tail in ("\n\n", "2. a\x0cb\n", "2. a\u2028b\n", "2. a\x85b\n"):
            for text in (APPROVED + tail,
                         (APPROVED + tail).replace("\n", "\r\n")):
                with self.subTest(text=text):
                    answer = self.publish(text)
                    self.assertEqual(answer.status, plan_publish.PUBLISHED,
                                     answer.detail)

    def test_j2_a_form_that_lacks_the_last_line_break_keeps_its_digest(self):
        # a caller's text without the final line break is the same plan
        first = self.publish(APPROVED.rstrip("\n"))
        self.assertEqual(first.status, plan_publish.PUBLISHED, first.detail)
        self.assertEqual(first.digest, plan_home.digest_of(APPROVED))


class OwnerHome(_Base):
    def test_j3_an_owners_plan_is_seen_before_and_after_ours(self):
        # before a plan of ours: the owner's comment is the home
        self.owner_comment(OWNER_TEXT)
        before = self.adapter.read_plan(TICKET)
        self.assertEqual(before.digest, plan_home.digest_of(OWNER_TEXT))
        self.assertEqual(before.version, "1")
        answer = self.tick()
        self.assertEqual(answer.status, plan_home.EXISTING)
        self.assertEqual(answer.author, "acct-owner")
        # after a plan of ours: the home is emptied in between (the owner's
        # comment is cleared), ours is published, then the owner comments, and
        # the newest plan of the home is the owner's
        self.scene["comments"] = []
        mine = self.publish(APPROVED)
        self.assertEqual(mine.status, plan_publish.PUBLISHED, mine.detail)
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(APPROVED))
        self.owner_comment(OWNER_TEXT)
        after = self.adapter.read_plan(TICKET)
        self.assertEqual(after.digest, plan_home.digest_of(OWNER_TEXT))

    def test_j3_a_planner_does_not_draft_over_an_owners_plan(self):
        self.owner_comment(OWNER_TEXT)
        first = self.tick()
        self.assertEqual(first.status, plan_home.EXISTING)
        # the harness's publish over the owner's home is a conflict, not a write
        answer = self.publish(APPROVED)
        self.assertEqual(answer.status, plan_publish.CONFLICT)
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(OWNER_TEXT))


class EndToEnd(_Base):
    def test_j4_publish_second_aba_lost_reply(self):
        first = self.publish(APPROVED)
        self.assertEqual(first.status, plan_publish.PUBLISHED, first.detail)
        second = self.publish(SECOND, base_version="1")
        self.assertEqual(second.status, plan_publish.PUBLISHED, second.detail)
        again = self.publish(APPROVED, base_version="2")
        self.assertEqual(again.status, plan_publish.PUBLISHED, again.detail)
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(APPROVED))
        # a lost reply: the write lands and the answer is lost; the same publish
        # settles the intent and records what the home holds
        self.scene["fail"] = "comment_after"
        lost = self.publish(SECOND, base_version="3")
        self.assertIn(lost.status, (plan_publish.UNVERIFIED,
                                    plan_publish.PUBLISHED), lost.detail)
        self.scene["fail"] = None
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(SECOND))

    def test_j4_kill_after_the_write_is_repaired(self):
        original = plan_publish._record_rows

        def killed(*args, **kwargs):
            raise RuntimeError("killed before the record")

        plan_publish._record_rows = killed
        try:
            with self.assertRaises(RuntimeError):
                self.publish(APPROVED)
        finally:
            plan_publish._record_rows = original
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(APPROVED), "the write landed")
        retry = self.publish(APPROVED)
        self.assertEqual(retry.status, plan_publish.PUBLISHED, retry.detail)
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(APPROVED))

    def test_j4_the_tick_path_over_the_real_home(self):
        # owner's comment -> the tick adopts it; ours -> the tick records ours;
        # a stranger's -> the tick refuses; an owner line endorses it
        self.owner_comment(OWNER_TEXT)
        adopted = self.tick()
        self.assertEqual(adopted.status, plan_home.EXISTING)
        self.assertEqual(adopted.author, "acct-owner")
        ours = self.tick()
        self.assertEqual(ours.status, plan_home.EXISTING)
        # a stranger's comment is not the owner's plan ...
        row = {"id": "s-1", "author": {"accountId": "acct-stranger"},
               "created": "2026-12-25T02:00:00", "body": SECOND}
        self.scene["comments"].append(row)
        refused = self.tick()
        self.assertIsInstance(refused, plan_home.PlanRefused)
        self.assertEqual(refused.code, plan_home.PLAN_NOT_ACTIONABLE)
        # ... until the owner writes the line for exactly that text
        adopted_line = plan_home.owner_line(TICKET,
                                            plan_home.digest_of(SECOND))
        import grant_register
        grant_register.AuthorityRegister(self.store).record_ruling(
            ifc.Ruling(ruling_id="RU-1", kind="owner_rule", text=adopted_line,
                       text_hash="h" * 64, source_id="github:comment:7",
                       author_kind="owner"))
        endorsed = self.tick()
        self.assertEqual(endorsed.status, plan_home.EXISTING)
        self.assertEqual(self.adapter.read_plan(TICKET).digest,
                         plan_home.digest_of(SECOND))


if __name__ == "__main__":
    unittest.main()
