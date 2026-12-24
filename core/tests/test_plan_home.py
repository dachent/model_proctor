#!/usr/bin/env python3
"""PLN-1 and PLN-2 on S-PLN-A's fake: the home, and which plan is current.

What this suite pins (plan line 188-189; 5.1 R002/R003, R013, R019, R051):

  * the ticket is the only plan home: the ledger records a locator and a
    digest, and `plans` has no column a body could live in;
  * which plan a ticket has is the newest `plan_current` event, never a row id;
    A, B, A is three events, one row each, and the third makes A current again;
  * an owner plan is used as-is with the digest the tracker states for it (a
    CRLF body makes any recomputation differ), and with `allowed_authors` set an
    unattributed plan is refused, not adopted;
  * a planless home is the empty `PlanView` answer and becomes a draft request
    that names `plans.digest`; every refusal means "not known" and drafts
    nothing; half a view, a number for a field and a text for a view are typed
    refusals;
  * a second tick on the same empty view is one event, and a draft is CONFLICT
    when the home moved since, or holds an owner's plan (R2).

Every database is created under a temporary directory; the environment and the
working directory are left as the module found them.

Run: python -m unittest discover -s core/tests -v
"""
import hashlib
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

import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402
from fake_tracker import FIRST_VERSION, TICKET, FakeTracker  # noqa: E402

CLI = ROOT / "core" / "plan_home.py"
OWNER = "acct-owner"
OUTSIDER = "acct-outsider"
APPROVED = ("## Implementation Plan\n"
            "Status: APPROVED\n"
            "1. Add the setting to the config.\n")
HOME = {"kind": "comment"}
OWNER_HOME = {"kind": "comment", "allowed_authors": [OWNER]}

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


def exact_sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def plan_of(body=APPROVED, digest=None, version="v1",
            locator="tracker:%s/comment/9" % TICKET):
    return ifc.PlanView(locator=locator,
                        digest=digest if digest is not None
                        else plan_home.digest_of(body),
                        version=version, body=body)


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnh-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "control.db"
        store = ledger_module.Ledger.create(self.db)
        store.create_ticket(store.connection(), TICKET, "A fixture ticket",
                            at="2026-12-24T00:00:00")
        store.close()
        self.store = ledger_module.Ledger.open(self.db)
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.fake = FakeTracker()
        self.fake.plans.clear()          # the fixture starts with a planless home

    def rows(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM plans ORDER BY rowid").fetchall()]

    def currents(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM events WHERE entity_type='plan_current' ORDER BY seq"
        ).fetchall()]

    def drafts(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM events WHERE entity_type='plan_draft' ORDER BY seq"
        ).fetchall()]

    def owner_plan(self, body=APPROVED, author=OWNER, locator=None):
        locator = locator or "tracker:%s/comment/9" % TICKET
        self.fake.plans[TICKET] = plan_of(body=body, locator=locator)
        self.fake.comments[TICKET] = [ifc.Comment(comment_id="9",
                                                  author_id=author,
                                                  at="2026-12-23T00:00:00",
                                                  body=body)]

    def go(self, home=OWNER_HOME):
        return plan_home.existing_or_draft(self.fake, self.store, self.conn,
                                           TICKET, home,
                                           at="2026-12-24T01:00:00")


class Read(_Base):
    def test_an_owner_plan_is_consumed_with_its_own_digest(self):
        body = "## Implementation Plan\r\nStatus: APPROVED\r\n1. Ship it.\r\n"
        stated = "3f" * 32
        self.fake.plans[TICKET] = plan_of(body=body, digest=stated)
        self.fake.comments[TICKET] = [ifc.Comment(
            comment_id="9", author_id=OWNER, at="2026-12-23T00:00:00",
            body=body)]
        answer = self.go()
        self.assertEqual(answer.status, plan_home.EXISTING)
        self.assertEqual(answer.digest, stated)
        self.assertNotEqual(answer.digest, plan_home.digest_of(body))
        self.assertNotEqual(answer.digest, exact_sha(body))
        (row,) = self.rows()
        self.assertEqual(row["digest"], stated)
        self.assertEqual(row["state"], "VERIFIED")
        (current,) = self.currents()
        payload = json.loads(current["payload"])
        self.assertEqual(payload["digest"], stated)
        self.assertEqual(payload["version"], "v1")

    def test_the_ledger_holds_a_locator_and_a_digest_only(self):
        columns = [row[1] for row in
                   self.conn.execute("PRAGMA table_info(plans)").fetchall()]
        for column in columns:
            self.assertNotIn(column, ("body", "text", "plan_text", "content"))
        self.owner_plan()
        self.go()
        (row,) = self.rows()
        self.assertNotIn(APPROVED, json.dumps(dict(row)))

    def test_a_planless_home_is_a_draft_request(self):
        answer = self.go()
        self.assertEqual(answer.status, plan_home.DRAFT)
        self.assertEqual(answer.request["round_binds"], "plans.digest")
        self.assertEqual(answer.request["base_version"], FIRST_VERSION)
        self.assertEqual(self.rows(), [])
        (event,) = self.drafts()
        self.assertEqual(json.loads(event["payload"])["round_binds"],
                         "plans.digest")

    def test_a_second_tick_on_the_same_empty_home_is_one_event(self):
        self.go()
        self.go()
        self.assertEqual(len(self.drafts()), 1,
                         "one fact on a still-empty home is one event")

    def test_a_refused_read_drafts_nothing(self):
        class Refusing(FakeTracker):
            def read_plan(self, key):
                raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                           ifc.ADAPTER_UNKNOWN, "unreadable")

        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(Refusing(), self.store, self.conn,
                                        TICKET, HOME)
        self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.drafts(), [])

    def test_half_a_plan_is_refused(self):
        for half in (plan_of(locator=""), plan_of(digest="")):
            self.fake.plans[TICKET] = half
            with self.assertRaises(plan_home.PlanRefused) as caught:
                self.go()
            self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)
            self.assertIn("half a plan", caught.exception.detail)
        self.assertEqual(self.rows(), [])

    def test_a_number_or_a_text_where_a_view_belongs_is_refused(self):
        for value in (7, "a plan", ifc.PlanView(locator=7, digest="d" * 64,
                                                 version="v1"),
                      ifc.PlanView(locator="x", digest=7, version="v1")):
            class Wrong(FakeTracker):
                def read_plan(self, key, value=value):
                    return value

            with self.assertRaises(plan_home.PlanRefused) as caught:
                plan_home.existing_or_draft(Wrong(), self.store, self.conn,
                                            TICKET, HOME)
            self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)

    def test_an_unattributed_plan_is_refused_where_authors_are_named(self):
        self.fake.plans[TICKET] = plan_of()
        self.fake.comments[TICKET] = []
        with self.assertRaises(plan_home.PlanRefused) as caught:
            self.go(OWNER_HOME)
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)
        self.assertIn("not the owner's", caught.exception.detail)
        self.assertEqual(self.rows(), [])

    def test_no_allowed_authors_means_nobody_is_the_owner(self):
        self.owner_plan(author=OWNER)
        with self.assertRaises(plan_home.PlanRefused) as caught:
            self.go({"kind": "comment"})
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)
        self.assertIn("not the owner's", caught.exception.detail)

    def test_an_outsider_is_not_adopted(self):
        self.owner_plan(author=OUTSIDER)
        with self.assertRaises(plan_home.PlanRefused) as caught:
            self.go(OWNER_HOME)
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)

    def test_an_allowed_author_is_adopted(self):
        self.owner_plan(author=OWNER)
        answer = self.go(OWNER_HOME)
        self.assertEqual(answer.status, plan_home.EXISTING)
        self.assertEqual(answer.author, OWNER)

    def test_a_body_without_the_marker_is_refused(self):
        self.fake.plans[TICKET] = plan_of(body="## Implementation Plan\n1. x\n")
        with self.assertRaises(plan_home.PlanRefused) as caught:
            self.go()
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)

    def test_an_open_clarification_is_refused(self):
        self.fake.plans[TICKET] = plan_of(
            body=APPROVED + "BLOCKED_CLARIFICATION: which branch?\n")
        with self.assertRaises(plan_home.PlanRefused) as caught:
            self.go()
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)

    def test_a_b_returns_a_to_current(self):
        # A, B, A: three events, one row each, and A is current again
        self.owner_plan(body=APPROVED)
        self.go()
        self.owner_plan(body=APPROVED + "2. Another step.\n")
        self.go()
        self.owner_plan(body=APPROVED)
        answer = self.go()
        self.assertEqual(answer.status, plan_home.EXISTING)
        self.assertEqual(len(self.rows()), 2, "A and B are two plans, one row each")
        facts = [json.loads(row["payload"]) for row in self.currents()]
        self.assertEqual([fact["digest"] for fact in facts][-1], answer.digest)
        self.assertEqual(facts[0]["digest"], facts[-1]["digest"],
                         "A is current again after B")
        self.assertEqual(len(facts), 3, "each read is one current event")


class Draft(_Base):
    def test_the_draft_binds_its_digest_and_its_base_version(self):
        body = "## Implementation Plan\nStatus: DRAFT\n1. Ship it.\n"
        made = plan_home.drafted(self.store, self.conn, TICKET, body, HOME,
                                 FIRST_VERSION, at="2026-12-24T02:00:00")
        self.assertEqual(made["status"], plan_home.DRAFT)
        self.assertEqual(made["digest"], plan_home.digest_of(body))
        (row,) = self.rows()
        self.assertEqual(row["state"], "DRAFT")
        (event,) = self.drafts()
        payload = json.loads(event["payload"])
        self.assertEqual(payload["base_version"], FIRST_VERSION)
        self.assertEqual(payload["round_binds"], "plans.digest")

    def test_the_same_draft_twice_is_one_row_and_one_event(self):
        body = "## Implementation Plan\nStatus: DRAFT\n1. Ship it.\n"
        plan_home.drafted(self.store, self.conn, TICKET, body, HOME, "", at="t1")
        plan_home.drafted(self.store, self.conn, TICKET, body, HOME, "", at="t2")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.drafts()), 1)

    def test_a_home_that_moved_since_is_conflict_and_nothing_is_written(self):
        self.owner_plan(body=APPROVED, locator="tracker:%s/comment/9" % TICKET)
        self.go()                       # current is at v1
        made = plan_home.drafted(self.store, self.conn, TICKET,
                                 "## Implementation Plan\nStatus: DRAFT\n1. x\n",
                                 HOME, "v0", at="2026-12-24T02:00:00")
        self.assertEqual(made["status"], plan_home.CONFLICT)
        self.assertFalse(made["written"])
        self.assertIn("moved", made["detail"])
        self.assertEqual(len(self.rows()), 1, "only the owner's plan is a row")

    def test_a_ticket_that_holds_an_owner_plan_is_conflict(self):
        self.owner_plan()
        self.go()
        made = plan_home.drafted(self.store, self.conn, TICKET,
                                 "## Implementation Plan\nStatus: DRAFT\n1. x\n",
                                 HOME, "v1", at="2026-12-24T02:00:00")
        self.assertEqual(made["status"], plan_home.CONFLICT)
        self.assertIn("owner", made["detail"])

    def test_a_draft_of_no_text_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused):
            plan_home.drafted(self.store, self.conn, TICKET, "  ", HOME, "")


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnh-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, document, relative=False):
        path = self.tmp / "plan.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        cwd = str(self.tmp) if relative else str(ROOT)
        return subprocess.run([sys.executable, str(CLI), "--plan",
                               "plan.json" if relative else str(path)],
                              capture_output=True, text=True, timeout=120,
                              cwd=cwd)

    def document(self, body=APPROVED):
        return {"home": {"kind": "comment"}, "ticket": {"key": TICKET},
                "plan": {"locator": "tracker:%s/comment/9" % TICKET,
                         "digest": exact_sha(body), "version": "v1",
                         "body": body}}

    def test_an_unapproved_plan_exits_one_with_its_code(self):
        done = self.run_cli(self.document("## Implementation Plan\n1. x\n"))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"],
                         plan_home.PLAN_NOT_ACTIONABLE)

    def test_an_approved_plan_exits_zero(self):
        done = self.run_cli(self.document())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], plan_home.EXISTING)

    def test_a_document_with_no_plan_is_a_draft_request(self):
        done = self.run_cli({"home": {"kind": "comment"},
                             "ticket": {"key": TICKET}, "plan": None})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], plan_home.DRAFT)

    def test_a_wrong_shape_is_one_typed_refusal(self):
        wrong = (["not", "an", "object"],
                 {"home": [], "ticket": {"key": TICKET}},
                 {"home": {"kind": "comment"}, "ticket": "PROJ-1"},
                 {"home": {"kind": "comment"}, "ticket": {"key": TICKET},
                  "plan": []},
                 {"home": {"kind": "comment"}, "ticket": {"key": TICKET},
                  "plan": {"locator": "x", "digest": 7, "body": APPROVED}})
        for document in wrong:
            with self.assertRaises((ifc.InterfaceRefused,
                                    plan_home.PlanRefused)) as caught:
                plan_home.classify(document)
            self.assertTrue(caught.exception.code)
        done = self.run_cli({"home": {"kind": "comment"}, "ticket": "PROJ-1"})
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stderr.strip(), "")
        self.assertEqual(json.loads(done.stdout)["code"], ifc.SCHEMA_REFUSED)

    def test_a_relative_path_runs_as_it_ships(self):
        done = self.run_cli(self.document(), relative=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], plan_home.EXISTING)


if __name__ == "__main__":
    unittest.main()
