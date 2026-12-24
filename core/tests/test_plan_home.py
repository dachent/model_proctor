#!/usr/bin/env python3
"""PLN-1 and PLN-2: the plan home, and whether a plan is used as-is.

What this suite pins (plan line 188-189, PLN-1 and PLN-2; 5.1 R002/R003,
R013, R019, R051):

  * the ticket is the only plan home: the ledger records a locator and a
    digest, and the `plans` table has no column a plan body could live in, so
    nothing here can become a second plan store;
  * an existing owner-authored plan is used **as-is**: the digest recorded is
    the digest the tracker states for the body it holds. A plan whose body
    reads back with CRLF is the case that tells the two apart — a digest
    recomputed over a normalised body would differ from the stated one;
  * a plan that is content-unusable is refused, not dispatched, and a tracker
    that cannot be read is refused as UNKNOWN: a missing plan is the only
    answer that becomes a planner-lane request (F-A02);
  * a missing plan's request names the field its round record binds
    (`plans.digest`), and the draft the planner returns is recorded DRAFT with
    its own digest — the artifact hash the council's round binds;
  * a new owner plan supersedes the one recorded before it, and a second call
    for the same plan records nothing new.

The adapter here is a local fake (`FakeTracker`): S-PLN-A's shared fakes were
not on the branch when this lane was cut, and the lane report says so. It
answers `ADAPTER_REFUSED` for a home with no plan and `ADAPTER_UNKNOWN` for a
tracker that cannot be read, which is the distinction this module needs.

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

import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
import plan_home  # noqa: E402

CLI = ROOT / "core" / "plan_home.py"
OWNER = "acct-owner"
OUTSIDER = "acct-outsider"

APPROVED = ("## Implementation Plan\n"
            "Status: APPROVED\n"
            "1. Add the setting to the config.\n"
            "2. Prove it refuses a loosened value.\n")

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
    """The digest of the text exactly as it is, with no normalisation."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class FakeTracker(object):
    """A tracker with one plan home: a comment, a description, or nothing.

    A home that holds no plan answers the lead's ruling: an empty `PlanView`
    (`locator=""`, `digest=""`, `version=<first publish's expected_version>`),
    which is an answer and not a refusal.
    """

    def __init__(self, plan=None, ticket="DEMO-1", comments=(), unknown=False,
                 raises=None, first_version=""):
        self.plan = plan
        self.ticket_key = ticket
        self.comments = list(comments)
        self.unknown = unknown
        self.raises = raises
        self.first_version = first_version
        self.calls = []

    def read_ticket(self, key):
        self.calls.append(("read_ticket", key))
        if self.unknown:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_ticket",
                                       ifc.ADAPTER_UNKNOWN, "unreadable")
        return ifc.TicketView(key=key, state="PLAN_DRAFT", revision=1,
                              title="A fixture ticket")

    def read_plan(self, key):
        self.calls.append(("read_plan", key))
        if self.unknown:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       ifc.ADAPTER_UNKNOWN, "unreadable")
        if self.raises is not None:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_plan",
                                       self.raises, "refused")
        if self.plan is None:
            return ifc.PlanView(locator="", digest="",
                                version=self.first_version, body=None)
        return self.plan

    def read_comments(self, key):
        self.calls.append(("read_comments", key))
        if self.unknown:
            raise ifc.InterfaceRefused("TrackerAdapter", "read_comments",
                                       ifc.ADAPTER_UNKNOWN, "unreadable")
        return list(self.comments)


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnh-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db_path = self.tmp / "control.db"
        self.store = ledger_module.Ledger.create(self.db_path)
        self.addCleanup(self.store.close)
        self.conn = self.store.connection()
        self.store.create_ticket(self.conn, "DEMO-1", "A fixture ticket",
                                 at="2026-12-24T00:00:00")
        self.home = {"kind": "comment"}

    def plan(self, body=APPROVED, digest=None, locator="tracker:DEMO-1/comment/1",
             version="v1"):
        return ifc.PlanView(locator=locator,
                            digest=digest if digest is not None
                            else exact_sha(body),
                            version=version, body=body)

    def rows(self, sql="SELECT * FROM plans ORDER BY rowid"):
        return self.conn.execute(sql).fetchall()

    def events(self, entity="plan_home"):
        return self.conn.execute(
            "SELECT * FROM events WHERE entity_type=? ORDER BY seq",
            (entity,)).fetchall()


class Read(_Base):
    def test_an_owner_plan_is_consumed_with_its_own_digest(self):
        # The body reads back with CRLF; the tracker states a digest only it
        # could have produced. A digest recomputed here -- normalised or not --
        # would differ from every one of these values.
        body = "## Implementation Plan\r\nStatus: APPROVED\r\n1. Ship it.\r\n"
        stated = "3f" * 32
        tracker = FakeTracker(plan=self.plan(body=body, digest=stated))
        answer = plan_home.existing_or_draft(tracker, self.store, self.conn,
                                             "DEMO-1", self.home)
        self.assertEqual(answer.status, plan_home.EXISTING)
        self.assertEqual(answer.digest, stated)
        self.assertNotEqual(answer.digest, plan_home.digest_of(body))
        self.assertNotEqual(answer.digest, exact_sha(body))
        (row,) = self.rows()
        self.assertEqual(row["digest"], stated)
        self.assertEqual(row["locator"], "tracker:DEMO-1/comment/1")
        self.assertEqual(row["state"], "VERIFIED")
        self.assertEqual(row["digest_source"], "owner_plan")

    def test_the_ledger_holds_a_locator_and_a_digest_only(self):
        columns = [row[1] for row in
                   self.conn.execute("PRAGMA table_info(plans)").fetchall()]
        self.assertIn("locator", columns)
        self.assertIn("digest", columns)
        for column in columns:
            self.assertNotIn(column, ("body", "text", "plan_text", "content"))
        tracker = FakeTracker(plan=self.plan())
        plan_home.existing_or_draft(tracker, self.store, self.conn, "DEMO-1",
                                    self.home)
        (row,) = self.rows()
        self.assertNotIn(APPROVED, json.dumps(dict(row)))

    def test_a_missing_plan_is_a_draft_request(self):
        tracker = FakeTracker()          # the empty view: the home holds none
        answer = plan_home.existing_or_draft(tracker, self.store, self.conn,
                                             "DEMO-1", self.home)
        self.assertEqual(answer.status, plan_home.DRAFT)
        self.assertEqual(answer.request["round_binds"], "plans.digest")
        self.assertEqual(answer.request["ticket_key"], "DEMO-1")
        self.assertIsNone(answer.request["digest"])
        self.assertEqual(self.rows(), [])
        (event,) = self.events()
        self.assertEqual(event["kind"], "decision")
        self.assertEqual(json.loads(event["payload"])["round_binds"],
                         "plans.digest")

    def test_an_empty_plan_view_is_missing(self):
        tracker = FakeTracker()
        tracker.plan = None
        tracker.first_version = "v4"
        answer = plan_home.existing_or_draft(tracker, self.store, self.conn,
                                             "DEMO-1", self.home)
        self.assertEqual(answer.status, plan_home.DRAFT)
        self.assertEqual(self.rows(), [])

    def test_a_refused_read_drafts_nothing(self):
        # the lead's ruling: every refusal means "not known", and a plan that
        # exists but could not be read is never drafted over
        for code in (ifc.ADAPTER_REFUSED, ifc.ADAPTER_UNKNOWN,
                     ifc.ADAPTER_REFUSED):
            tracker = FakeTracker(raises=code)
            with self.assertRaises(plan_home.PlanRefused) as caught:
                plan_home.existing_or_draft(tracker, self.store, self.conn,
                                            "DEMO-1", self.home)
            self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)
            self.assertIn(code, caught.exception.detail)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.events(), [])

    def test_half_a_plan_is_refused(self):
        for half in (ifc.PlanView(locator="tracker:DEMO-1/comment/1",
                                  digest="", version="v1", body=None),
                     ifc.PlanView(locator="", digest="d" * 64,
                                  version="v1", body=None)):
            tracker = FakeTracker(plan=half)
            with self.assertRaises(plan_home.PlanRefused) as caught:
                plan_home.existing_or_draft(tracker, self.store, self.conn,
                                            "DEMO-1", self.home)
            self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)
            self.assertIn("half a plan", caught.exception.detail)
        self.assertEqual(self.rows(), [])

    def test_an_unreadable_tracker_is_not_drafted(self):
        tracker = FakeTracker(unknown=True)
        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(tracker, self.store, self.conn,
                                        "DEMO-1", self.home)
        self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.events(), [])

    def test_a_new_owner_plan_supersedes_the_recorded_one(self):
        first = FakeTracker(plan=self.plan(body=APPROVED,
                                           locator="tracker:DEMO-1/comment/1"))
        plan_home.existing_or_draft(first, self.store, self.conn, "DEMO-1",
                                    self.home)
        body = APPROVED + "3. A second line the owner added.\n"
        second = FakeTracker(plan=self.plan(body=body,
                                            locator="tracker:DEMO-1/comment/2"))
        answer = plan_home.existing_or_draft(second, self.store, self.conn,
                                             "DEMO-1", self.home)
        self.assertEqual(answer.status, plan_home.EXISTING)
        rows = {row["id"]: row for row in self.rows()}
        states = sorted(row["state"] for row in rows.values())
        self.assertEqual(states, ["SUPERSEDED", "VERIFIED"])
        current = [row for row in rows.values() if row["state"] == "VERIFIED"]
        self.assertEqual(current[0]["locator"], "tracker:DEMO-1/comment/2")

    def test_a_second_call_for_the_same_plan_records_nothing_new(self):
        tracker = FakeTracker(plan=self.plan())
        plan_home.existing_or_draft(tracker, self.store, self.conn, "DEMO-1",
                                    self.home)
        before = len(self.events())
        again = plan_home.existing_or_draft(tracker, self.store, self.conn,
                                           "DEMO-1", self.home)
        self.assertEqual(again.status, plan_home.EXISTING)
        self.assertFalse(again.recorded)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.events()), before)


class Usable(_Base):
    def test_an_unusable_plan_is_refused_not_dispatched(self):
        body = "## Implementation Plan\n1. Ship it.\n"   # no approved marker
        tracker = FakeTracker(plan=self.plan(body=body))
        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(tracker, self.store, self.conn,
                                        "DEMO-1", self.home)
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)
        self.assertIn("approved", caught.exception.detail)
        self.assertEqual(self.rows(), [])

    def test_an_open_clarification_is_not_actionable(self):
        body = APPROVED + "BLOCKED_CLARIFICATION: which branch is released?\n"
        tracker = FakeTracker(plan=self.plan(body=body))
        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(tracker, self.store, self.conn,
                                        "DEMO-1", self.home)
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)
        self.assertIn("clarification", caught.exception.detail)

    def test_a_closed_clarification_does_not_block_the_plan(self):
        body = APPROVED + "BLOCKED_CLARIFICATION: released from main - closed.\n"
        tracker = FakeTracker(plan=self.plan(body=body))
        answer = plan_home.existing_or_draft(tracker, self.store, self.conn,
                                             "DEMO-1", self.home)
        self.assertEqual(answer.status, plan_home.EXISTING)

    def test_a_plan_without_a_digest_is_unknown(self):
        tracker = FakeTracker(plan=self.plan(digest=""))
        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(tracker, self.store, self.conn,
                                        "DEMO-1", self.home)
        self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)
        self.assertEqual(self.rows(), [])

    def test_a_plan_by_an_outsider_is_not_consumed(self):
        body = APPROVED
        home = {"kind": "comment", "allowed_authors": [OWNER]}
        plan = self.plan(body=body, locator="tracker:DEMO-1/comment/7")
        comments = [ifc.Comment(comment_id="7", author_id=OUTSIDER,
                                at="2026-12-23T00:00:00", body=body)]
        tracker = FakeTracker(plan=plan, comments=comments)
        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(tracker, self.store, self.conn,
                                        "DEMO-1", home)
        self.assertEqual(caught.exception.code, plan_home.PLAN_NOT_ACTIONABLE)
        self.assertIn("author", caught.exception.detail)

    def test_a_plan_by_an_allowed_author_is_consumed(self):
        body = APPROVED
        home = {"kind": "comment", "allowed_authors": [OWNER]}
        plan = self.plan(body=body, locator="tracker:DEMO-1/comment/7")
        comments = [ifc.Comment(comment_id="7", author_id=OWNER,
                                at="2026-12-23T00:00:00", body=body)]
        tracker = FakeTracker(plan=plan, comments=comments)
        answer = plan_home.existing_or_draft(tracker, self.store, self.conn,
                                             "DEMO-1", home)
        self.assertEqual(answer.status, plan_home.EXISTING)
        self.assertEqual(answer.author, OWNER)


class Shapes(_Base):
    def test_an_adapter_that_answers_nothing_is_refused(self):
        class Nothing(FakeTracker):
            def read_plan(self, key):
                return None

        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(Nothing(), self.store, self.conn,
                                        "DEMO-1", self.home)
        self.assertEqual(caught.exception.code, plan_home.PLAN_UNKNOWN)
        self.assertEqual(self.rows(), [])

    def test_a_ticket_with_no_key_is_refused(self):
        for key in (None, "", "   ", 7):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                plan_home.existing_or_draft(FakeTracker(), self.store,
                                            self.conn, key, self.home)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_draft_of_a_ticket_with_no_key_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            plan_home.drafted(self.store, self.conn, None, APPROVED, self.home)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Restart(_Base):
    def test_a_restart_records_nothing_new(self):
        tracker = FakeTracker(plan=self.plan())
        plan_home.existing_or_draft(tracker, self.store, self.conn, "DEMO-1",
                                    self.home)
        self.store.close()
        again = ledger_module.Ledger.open(self.db_path)
        self.addCleanup(again.close)
        answer = plan_home.existing_or_draft(tracker, again, again.connection(),
                                             "DEMO-1", self.home)
        self.assertEqual(answer.status, plan_home.EXISTING)
        self.assertFalse(answer.recorded)
        rows = again.connection().execute("SELECT COUNT(*) FROM plans").fetchone()
        self.assertEqual(rows[0], 1, "one plan, one row, after a restart")


class Home(_Base):
    def test_an_unknown_home_is_refused(self):
        tracker = FakeTracker(plan=self.plan())
        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(tracker, self.store, self.conn,
                                        "DEMO-1", {"kind": "wiki"})
        self.assertEqual(caught.exception.code, plan_home.PLAN_HOME_REFUSED)
        self.assertIn("comment", caught.exception.detail)
        self.assertEqual(tracker.calls, [])

    def test_a_home_that_is_not_an_object_is_refused(self):
        tracker = FakeTracker(plan=self.plan())
        with self.assertRaises(plan_home.PlanRefused) as caught:
            plan_home.existing_or_draft(tracker, self.store, self.conn,
                                        "DEMO-1", None)
        self.assertEqual(caught.exception.code, plan_home.PLAN_HOME_REFUSED)


class Draft(_Base):
    def test_the_draft_binds_its_digest_to_the_round(self):
        body = "## Implementation Plan\nStatus: DRAFT\n1. Ship it.\n"
        made = plan_home.drafted(self.store, self.conn, "DEMO-1", body,
                                 self.home, at="2026-12-24T01:00:00")
        self.assertEqual(made["digest"], plan_home.digest_of(body))
        self.assertEqual(made["round_binds"], "plans.digest")
        (row,) = self.rows()
        self.assertEqual(row["state"], "DRAFT")
        self.assertEqual(row["digest"], made["digest"])
        self.assertEqual(row["digest_source"], "drafted")
        # the digest the round is bound to is the one the plan row holds
        bound = self.conn.execute(
            "SELECT digest FROM plans WHERE id=?", (made["plan_id"],)).fetchone()
        self.assertEqual(bound[0], made["digest"])

    def test_a_draft_of_no_text_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused):
            plan_home.drafted(self.store, self.conn, "DEMO-1", "  ", self.home)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="plnh-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_cli(self, document):
        path = self.tmp / "plan.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return subprocess.run([sys.executable, str(CLI), "--plan", str(path)],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(ROOT))

    def document(self, body, digest=None):
        return {"home": {"kind": "comment"},
                "ticket": {"key": "DEMO-1"},
                "plan": {"locator": "tracker:DEMO-1/comment/1",
                         "digest": digest or exact_sha(body),
                         "version": "v1", "body": body}}

    def test_an_unapproved_plan_exits_one_with_its_code(self):
        done = self.run_cli(self.document("## Implementation Plan\n1. x\n"))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], plan_home.PLAN_NOT_ACTIONABLE)

    def test_an_approved_plan_exits_zero(self):
        done = self.run_cli(self.document(APPROVED))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["status"], plan_home.EXISTING)
        self.assertTrue(report["ok"])

    def test_a_document_with_no_plan_is_a_draft_request(self):
        document = {"home": {"kind": "comment"}, "ticket": {"key": "DEMO-1"},
                    "plan": None}
        done = self.run_cli(document)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], plan_home.DRAFT)

    def test_a_document_of_the_wrong_shape_is_one_typed_refusal(self):
        wrong = (["not", "an", "object"],
                 {"home": [], "ticket": {"key": "DEMO-1"}},
                 {"home": {"kind": "comment"}, "ticket": "DEMO-1"},
                 {"home": {"kind": "comment"}, "ticket": {"key": "DEMO-1"},
                  "plan": []},
                 {"home": {"kind": "comment"}, "ticket": {"key": "DEMO-1"},
                  "plan": {"locator": "x", "digest": "d" * 64, "body": 7}},
                 {"home": {"kind": "comment"}, "ticket": {"key": "DEMO-1"},
                  "plan": {"locator": "x", "digest": 7, "body": APPROVED}})
        for document in wrong:
            with self.assertRaises((ifc.InterfaceRefused,
                                    plan_home.PlanRefused)) as caught:
                plan_home.classify(document)
            self.assertTrue(caught.exception.code)

    def test_a_document_of_the_wrong_shape_exits_one_without_a_traceback(self):
        done = self.run_cli({"home": {"kind": "comment"}, "ticket": "DEMO-1"})
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(done.stderr.strip(), "",
                         "a refusal, not a traceback: " + done.stderr)
        self.assertEqual(json.loads(done.stdout)["code"], ifc.SCHEMA_REFUSED)

    def test_a_relative_path_runs_as_it_ships(self):
        # the default clock, a relative path and the cwd a caller has, not a
        # path this test wrote into the repository
        (self.tmp / "plan.json").write_text(json.dumps(self.document(APPROVED)),
                                            encoding="utf-8")
        done = subprocess.run([sys.executable, str(CLI), "--plan", "plan.json"],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads(done.stdout)["status"], plan_home.EXISTING)


if __name__ == "__main__":
    unittest.main()
