#!/usr/bin/env python3
"""PLN-4: the field write over a version, the verification, and one use.

Every ruling of the 2026-12-24 review has its scene here:

  * the field's text carries everything a verifier needs (A1): the body, the
    request id, the nonce, the run, the lane, the plan's locator and digest and
    the signature, so `parse()` rebuilds and re-signs it;
  * mint takes the plan binding `dispatchable()` answers (A2) and refuses a
    digest or a locator that was not read back;
  * the times: `issued <= now < expires`, finite, and a clock before the
    ticket's newest ledger event is refused (A3); `write()` refuses an expired
    assignment;
  * `write()` reads the field, writes over that version, and reads it back: one
    value then another is `landed and overwritten`, refused with its name (A5);
  * `verify()` reads the field now and compares the ticket, the lane, the run,
    the locator *and* the digest (A2): another person's text, an older assignment
    and a moved plan are each refused with their name;
  * `use()` spends an assignment once, and a second use is refused whatever
    project or run it names (A4);
  * the control drives mint, write, verify and a second use (A6).

The tracker here is a local fake with one value and one version per field, since
S-PLN-A's `read_field` is not in this branch yet; the writer, the gate and the
store are the real ones. Keys, digests and times are invented.

Run: python -m unittest discover -s core/tests -v
"""
import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
from collections import namedtuple
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests" / "fakes"))   # the fakes, by path

import assignment  # noqa: E402
import incidents_migrate  # noqa: E402
import interfaces as ifc  # noqa: E402
import lease_store as leases_module  # noqa: E402
import ledger as ledger_module  # noqa: E402
import outbound_gate  # noqa: E402
import remote_writes  # noqa: E402
import state_schema  # noqa: E402

CLI = ROOT / "core" / "assignment.py"
RUNNER = ROOT / "harnesses" / "kimi-code" / "runner" / "runner.py"
DELEGATE = ROOT / "harnesses" / "kimi-code" / "delegate" / "delegate.py"

KEY = "not-a-real-key-2f4c9d"      # an invented signer, never a credential
NONCE = "nonce-0001"
TICKET = "PROJ-1"
LANE = "s1/pln-d"
RUN = "run-0001"
DIGEST = "d" * 64
LOCATOR = "comment:1"
FIELD = "assignment"
POLICY = {"scan": "secret-engine/v1", "fail_closed": True}
NOW = 1798000000.0

# What `TrackerAdapter.read_field` answers (S-PLN-A's `FieldView`): the value and
# the adapter's own version token.
View = namedtuple("View", "value version")


class Binding(object):
    """What plan_publish.dispatchable() answers: a digest and a locator."""
    locator = LOCATOR
    digest = DIGEST
    version = "v1"

    def __init__(self, locator=LOCATOR, digest=DIGEST):
        self.locator = locator
        self.digest = digest
        self.version = "v1"


class FakeFields(object):
    """One value and one version per field, with the key in a note comment.

    The convention S-PLN-A's frozen text fixes: a write keeps the key in a note
    comment written *after* the field, and a lookup answers `Found(kind="field")`
    with the hash of the field's current value, alone.
    """

    def __init__(self):
        self.fields = {}
        self.notes = {}
        self.keys = {}
        self.writes = 0
        self.replace_after_write = False

    def _now(self, key, field):
        return self.fields.get((key, field))

    def read_field(self, key, field):
        if not key or not field:
            raise ifc.InterfaceRefused("FakeFields", "read_field",
                                       ifc.ARGUMENT_MISSING)
        found = self._now(key, field)
        if found is None:
            return View("", "0")
        value, version = found
        return View(value, version)

    def read_comments(self, key):
        return list(self.notes.get(key, ()))

    def lookup_by_key(self, intent_key):
        if not intent_key:
            raise ifc.InterfaceRefused("FakeFields", "lookup_by_key",
                                       ifc.ARGUMENT_MISSING)
        if intent_key not in self.keys:
            raise ifc.InterfaceRefused("FakeFields", "lookup_by_key",
                                       ifc.KEY_LOOKUP_MISSING, intent_key)
        return self.keys[intent_key]

    def set_field(self, key, field, value, expected_version, intent_key):
        if not key or not field or not value:
            raise ifc.InterfaceRefused("FakeFields", "set_field",
                                       ifc.ARGUMENT_MISSING)
        if not intent_key:
            raise ifc.InterfaceRefused("FakeFields", "set_field",
                                       ifc.INTENT_KEY_REQUIRED)
        found = self._now(key, field)
        current = "0" if found is None else found[1]
        if current != expected_version:
            raise ifc.InterfaceRefused(
                "FakeFields", "set_field", ifc.VERSION_CONFLICT,
                "%r is at %r, not %r" % (field, current, expected_version))
        self.writes += 1
        self.fields[(key, field)] = (value, "v%d" % self.writes)
        self.notes.setdefault(key, []).append(
            ifc.Comment("c-%d" % self.writes, "author-1",
                        "2026-12-24T00:00:00", body=value, key=intent_key))
        remote_id = "field:%s:%s" % (key, field)
        self.keys[intent_key] = ifc.Found(
            intent_key, remote_id, "field",
            body_hash=hashlib.sha256(value.encode("utf-8")).hexdigest())
        if self.replace_after_write:
            self.fields[(key, field)] = (value + "-other", "v-over")
        return ifc.Delivery("read_back", key=intent_key, remote_id=remote_id,
                            read_back=value)


def expected(**over):
    fields = dict(ticket_key=TICKET, lane=LANE, run_id=RUN,
                  plan_locator=LOCATOR, plan_digest=DIGEST, now=NOW + 30,
                  not_before=assignment.NO_EVENT, minted_nonce=NONCE)
    fields.update(over)
    return assignment.Expected(**fields)


def minted(store=None, **over):
    fields = dict(binding=Binding(), ticket_key=TICKET, lane=LANE, run_id=RUN,
                  request_id="req-0001", nonce=NONCE, key=KEY, ttl_s=600,
                  clock=lambda: NOW)
    fields.update(over)
    return assignment.mint(store, **fields)


_TEMPLATE = []


def template_db():
    """One migrated store per process; a test copies it instead of building it."""
    if not _TEMPLATE:
        root = Path(tempfile.mkdtemp(prefix="asgt-"))
        conn = state_schema.open_control(root / "control.db", create=True)
        (root / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        incidents_migrate.import_json(conn)
        conn.close()
        _TEMPLATE.append(root / "control.db")
    return _TEMPLATE[0]


class _Store(unittest.TestCase):
    """A real control.db, the real gate, the real writer, a fake tracker."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="asgw-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        origin = template_db()
        for name in ("control.db", "control.db-wal", "control.db-shm"):
            if (origin.parent / name).exists():
                shutil.copyfile(str(origin.parent / name),
                                str(self.root / name))
        self.db = self.root / "control.db"
        self.ledger = ledger_module.Ledger.open(self.db)
        self.addCleanup(self.ledger.close)
        self.leases = leases_module.LeaseStore(self.db)
        self.addCleanup(self.leases.close)
        self.gate = outbound_gate.OutboundGate(conn=self.ledger.connection(),
                                               lane=LANE, policy=POLICY)
        self.tracker = FakeFields()
        self.adapter = self.gate.gated_tracker(self.tracker)
        self.writer = remote_writes.RemoteWriter(
            self.db, lane=LANE, policy=POLICY, repo="example/repo",
            settle_seconds=30, lease_store=self.leases,
            sleep=lambda seconds: None)
        self.addCleanup(self.writer.close)

    def intents(self):
        return self.ledger.connection().execute(
            "SELECT * FROM remote_write_intents").fetchall()


class Mint(unittest.TestCase):
    def test_the_field_text_carries_everything_a_verifier_needs(self):
        one = minted()
        body = json.loads(one.text())
        for name in ("schema", "assignment_id", "request_id", "ticket_key",
                     "lane", "run_id", "locator", "digest", "nonce",
                     "issued_at", "expires_at", "intent_key", "signature"):
            self.assertIn(name, body)
        self.assertEqual(body["run_id"], RUN)
        self.assertEqual(body["lane"], LANE)
        self.assertEqual(assignment.parse(one.text(), KEY).text(), one.text())

    def test_no_assignment_without_a_binding_that_was_read_back(self):
        for binding in (None, {"digest": DIGEST, "locator": LOCATOR},
                        Binding(digest=""), Binding(locator=""),
                        Binding(locator=None)):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                minted(binding=binding)
            self.assertIn(caught.exception.code,
                          (ifc.ARGUMENT_MISSING, ifc.POLICY_REFUSED),
                          binding)

    def test_a_nan_clock_is_refused_not_a_value_error(self):
        for clock in (float("nan"), float("inf"), "now", True):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                minted(clock=lambda value=clock: value)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_missing_subject_or_signer_is_refused(self):
        for kwargs in ({"key": ""}, {"nonce": ""}, {"ticket_key": ""},
                       {"lane": ""}, {"run_id": ""}, {"request_id": ""},
                       {"ttl_s": 0}, {"ttl_s": "600"}, {"ttl_s": True}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                minted(**kwargs)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_two_signers_make_two_assignments(self):
        self.assertNotEqual(minted().signature, minted(key=KEY + "-x").signature)

    def test_a_text_that_is_not_an_assignment_is_refused(self):
        one = minted()
        text = json.loads(one.text())
        for broken in ("not json", json.dumps({"schema": assignment.SCHEMA}),
                       json.dumps(dict(text, ticket_key="")),
                       json.dumps(dict(text, signature="" ))):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                assignment.parse(broken, KEY)
            self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)

    def test_a_text_signed_with_another_key_is_refused(self):
        one = minted()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.parse(one.text(), KEY + "-other")
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("signature", str(caught.exception))


class Write(_Store):
    def test_one_field_write_over_the_version_read(self):
        one = minted(self.ledger)
        first = assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        self.assertEqual(first.state, "confirmed")
        self.assertEqual(first.read_back, one.text())
        self.assertEqual(self.tracker.fields[(TICKET, FIELD)][0], one.text())
        rows = self.intents()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["key"], one.intent_key)
        self.assertEqual(rows[0]["kind"], assignment.FIELD_WRITE)
        # the run the write names is the assignment's own, not a caller's default
        self.assertEqual(rows[0]["run_id"], one.run_id)

    def test_a_write_over_the_version_it_read_keeps_another_edit_visible(self):
        # nobody's value is destroyed: a version that moved between the read and
        # the write is VERSION_CONFLICT and nothing is written
        class Moving(FakeFields):
            def set_field(self, key, field, value, expected_version, intent_key):
                self.fields[(key, field)] = ("someone else", "v-moved")
                return FakeFields.set_field(self, key, field, value,
                                            expected_version, intent_key)

        self.tracker.replace_after_write = False
        moving = Moving()
        adapter = self.gate.gated_tracker(moving)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(self.writer, adapter, minted(self.ledger),
                             now=NOW + 30)
        self.assertIn(caught.exception.code,
                      (ifc.VERSION_CONFLICT, ifc.ADAPTER_UNKNOWN))
        self.assertEqual(moving.fields[(TICKET, FIELD)][0], "someone else")

    def test_the_same_assignment_twice_is_one_intent(self):
        one = minted(self.ledger)
        first = assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        again = assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        self.assertEqual(again.intent_key, first.intent_key)
        self.assertEqual(len(self.intents()), 1)
        self.assertEqual(len(self.tracker.fields), 1)

    def test_a_second_body_under_a_spent_key_is_refused(self):
        # a spent nonce cannot be minted again (D8's event), and a second body
        # under the assignment's key is refused by the writer
        first = minted(self.ledger)
        assignment.write(self.writer, self.adapter, first, now=NOW + 30)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            minted(self.ledger, clock=lambda: NOW + 5)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        # a re-mint of the spent nonce under another request is still the same
        # nonce, so the mint event is the same one (D8)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            minted(self.ledger, request_id="req-0002", clock=lambda: NOW + 6)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        other = minted(None, clock=lambda: NOW + 5)
        self.assertEqual(other.intent_key, first.intent_key)
        self.assertNotEqual(other.text(), first.text())
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            assignment.write(self.writer, self.adapter, other, now=NOW + 30)
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)

    def test_an_overwritten_assignment_is_not_ours(self):
        self.tracker.replace_after_write = True
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(self.writer, self.adapter, minted(self.ledger),
                             now=NOW + 30)
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)
        self.assertIn(assignment.OVERWRITTEN, str(caught.exception))

    def test_an_expired_assignment_is_not_written(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(self.writer, self.adapter, minted(self.ledger),
                             now=NOW + 601)
        self.assertEqual(caught.exception.code, ifc.GRANT_EXPIRED)
        self.assertEqual(self.tracker.fields, {})

    def test_a_write_nobody_can_confirm_is_not_settled(self):
        class Deaf(FakeFields):
            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("FakeFields", "lookup_by_key",
                                           ifc.ADAPTER_UNKNOWN, "502")

            def set_field(self, key, field, value, expected_version, intent_key):
                raise RuntimeError("no reply")

        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(self.writer, self.gate.gated_tracker(Deaf()),
                             minted(self.ledger), now=NOW + 30)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("not settled", str(caught.exception))

    def test_a_field_without_a_version_cannot_be_written_over(self):
        class NoVersion(FakeFields):
            def read_field(self, key, field):
                return View("something", "")

        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(self.writer, self.gate.gated_tracker(NoVersion()),
                             minted(self.ledger), now=NOW + 30)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("version", str(caught.exception))


class Verify(_Store):
    def written(self, one=None, **over):
        one = one or minted(self.ledger)
        assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        return one

    def expected_here(self, **over):
        fields = dict(not_before=assignment.newest_event_at(self.ledger, TICKET),
                      minted_nonce=assignment.newest_nonce(self.ledger, TICKET,
                                                           LANE))
        fields.update(over)
        return expected(**fields)

    def test_the_assignment_on_the_field_verifies(self):
        one = self.written()
        checked = assignment.verify(self.adapter, self.expected_here(), key=KEY)
        self.assertEqual(checked.assignment_id, one.assignment_id)
        self.assertEqual(checked.run_id, RUN)
        self.assertEqual(checked.text, one.text())

    def test_another_persons_text_is_refused(self):
        # a second assignment written over ours: forged for this key, so the
        # signature is the refusal
        self.written()
        other = minted(nonce="nonce-0002", key=KEY + "-other")
        self.tracker.fields[(TICKET, FIELD)] = (other.text(), "v-other")
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("signature", str(caught.exception))

    def test_an_older_assignment_is_refused(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(
                run_id="run-0002"), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("run_id", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(
                ticket_key="PROJ-2"), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(
                lane="s1/other"), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)

    def test_a_moved_plan_is_refused_in_locator_and_digest(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(
                plan_locator="comment:2"), key=KEY)
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)
        self.assertIn("locator", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(
                plan_digest="e" * 64), key=KEY)
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)
        self.assertIn("digest", str(caught.exception))

    def test_a_clock_that_went_back_is_refused(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(now=NOW - 10),
                              key=KEY)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("issued", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter,
                              self.expected_here(
                                  now=NOW + 1,
                                  not_before="2026-12-24T00:00:00"),
                              key=KEY)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("went back", str(caught.exception))

    def test_an_expired_assignment_is_refused(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(now=NOW + 600),
                              key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_EXPIRED)

    def test_an_older_minted_nonce_is_refused(self):
        # D8: the newest minted nonce for this ticket and lane is the one that
        # may be running
        one = minted(self.ledger)
        assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        newer = minted(self.ledger, nonce="nonce-0002", clock=lambda: NOW + 1)
        self.assertEqual(newer.intent_key == one.intent_key, False)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("older assignment", str(caught.exception))

    def test_a_field_that_holds_nothing_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("holds nothing", str(caught.exception))

    def test_a_signature_that_is_not_hex_is_refused(self):
        one = minted(self.ledger)
        text = json.loads(one.text())
        text["signature"] = "z" * 64
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.parse(json.dumps(text), KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("hex", str(caught.exception))

    def test_a_text_over_the_limit_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.parse("x" * (assignment.TEXT_LIMIT + 1), KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("limit", str(caught.exception))

    def test_a_text_that_nests_too_deeply_is_refused(self):
        # under the 16 KB ceiling, and deeper than the parser may recurse
        deep = "[" * 4000 + "]" * 4000
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.parse(deep, KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)

    def test_not_before_is_required(self):
        one = self.written()
        for over in ({"not_before": ""}, {"minted_nonce": ""}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                assignment.verify(self.adapter, self.expected_here(**over),
                                  key=KEY)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)
            self.assertIn(list(over)[0], str(caught.exception))

    def test_a_nan_now_is_refused(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, self.expected_here(now=float("nan")),
                              key=KEY)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_nothing_about_the_expectation_is_optional(self):
        for over in ({"ticket_key": ""}, {"lane": ""}, {"run_id": ""},
                     {"plan_locator": ""}, {"plan_digest": ""}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                assignment.verify(self.adapter, self.expected_here(**over),
                                  key=KEY)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Use(_Store):
    def checked(self, one=None, **over):
        one = one or minted(self.ledger)
        assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        fields = dict(ticket_key=TICKET, lane=LANE, run_id=RUN,
                      plan_locator=LOCATOR, plan_digest=DIGEST, now=NOW + 30,
                      not_before=assignment.newest_event_at(self.ledger, TICKET),
                      minted_nonce=one.nonce)
        fields.update(over)
        return (one, assignment.verify(self.adapter,
                                       assignment.Expected(**fields), key=KEY))

    def used(self, verified, **over):
        fields = dict(project_id="proj-fixture", run_id=RUN,
                      ticket_key=TICKET, lane=LANE, at="2026-12-24T00:00:00",
                      now=NOW + 30)
        fields.update(over)
        return assignment.use(self.ledger, self.ledger.connection(), verified,
                              **fields)

    def test_one_use_ever(self):
        one, checked = self.checked()
        row = self.used(checked)
        self.assertEqual(row["event_id"], "assignment-used-" + hashlib.sha256(
            NONCE.encode("utf-8")).hexdigest()[:24])
        for over in ({}, {"project_id": "proj-other"}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.used(checked, **over)
            self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
            self.assertIn(one.assignment_id, str(caught.exception))
        rows = self.ledger.events(assignment.USE_ENTITY, one.assignment_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].payload["run_id"], RUN)

    def test_a_use_without_a_subject_is_refused(self):
        one, checked = self.checked()
        for over in ({"project_id": ""}, {"run_id": ""}, {"at": ""},
                     {"ticket_key": ""}, {"lane": ""}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.used(checked, **over)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_verified_that_nobody_made_is_refused(self):
        # D3: the mark is an object this module holds; a Verified built by hand,
        # or a plain record, never spends an assignment
        one = minted(self.ledger)
        hand_made = assignment.Verified(one.assignment_id, TICKET, LANE, RUN,
                                        LOCATOR, DIGEST, NONCE, one.intent_key,
                                        "v1", one.issued_at, one.expires_at,
                                        one.text(), None)
        for value in (hand_made, one, None):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.used(value)
            self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertEqual(self.ledger.events(assignment.USE_ENTITY,
                                            one.assignment_id), [])

    def test_a_verified_whose_fields_were_replaced_is_refused(self):
        # E2: use() believes the SIGNED text, not the object's fields, so
        # dataclasses.replace() cannot carry a mark to another run
        one, checked = self.checked()
        for over in ({"run_id": "r9"}, {"ticket_key": "PROJ-2"},
                     {"lane": "s1/other"}):
            moved = replace(checked, **over)
            fields = dict(project_id="proj-fixture", run_id=RUN,
                          ticket_key=TICKET, lane=LANE,
                          at="2026-12-24T00:00:00", now=NOW + 30)
            fields.update({name: value for name, value in over.items()})
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.used(moved, **fields)
            self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
            self.assertIn("another start", str(caught.exception))
        self.assertEqual(self.ledger.events(assignment.USE_ENTITY,
                                            one.assignment_id), [])

    def test_a_use_for_another_run_or_ticket_is_refused(self):
        one, checked = self.checked()
        for over in ({"run_id": "run-other"}, {"ticket_key": "PROJ-2"},
                     {"lane": "s1/other"}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.used(checked, **over)
            self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
            self.assertIn("another start", str(caught.exception))

    def test_an_assignment_that_expires_before_the_run_is_refused(self):
        one, checked = self.checked()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            self.used(checked, now=NOW + 600)
        self.assertEqual(caught.exception.code, ifc.GRANT_EXPIRED)
        self.assertEqual(self.ledger.events(assignment.USE_ENTITY,
                                            one.assignment_id), [])


class Unmanaged(unittest.TestCase):
    """The unmanaged verbs are untouched: a golden of the CLI surface."""

    GOLDEN_VERBS = ("lane", "init", "dispatch", "verify", "accept", "record",
                    "status")
    #: WIRE-B's managed mode added the `verify-assignment` verb and its own
    #: flags (`--field`, `--key-file`, `--lane`, `--ledger`, `--now`,
    #: `--plan-digest`, `--plan-locator`, `--run-id`, `--text-file`,
    #: `--ticket`). Each is gated by the verb it belongs to — the reader below
    #: reads one flag per `add_parser` block, so a flag added to another verb's
    #: block shows up as that verb's, and one added outside every block (accepted
    #: by every verb) would show as `*`. Every verb and every other pair is as it
    #: was.
    GOLDEN_PAIRS = (
        ("!= lane", "--state-dir"), ("!= lane", "--workspace"),
        ("!= status", "--task"),
        ("== accept", "--allow-detached-payload"),
        ("== accept", "--allow-nondiscriminating"),
        ("== accept", "--allow-zero-dispatch"),
        ("== dispatch", "--agent-map"), ("== dispatch", "--delegate"),
        ("== dispatch", "--reset-provider-gate"), ("== init", "--reinit"),
        ("== journal", "--ack"), ("== journal", "--state-dir"),
        ("== journal", "--workspace"),
        ("== record", "--pricing"), ("== record", "--wire"),
        ("== timeouts", "--delegate"), ("== timeouts", "--task"),
        ("== verify-assignment", "--field"),
        ("== verify-assignment", "--key-file"),
        ("== verify-assignment", "--lane"),
        # the keyless form's own store: `verify-assignment` reads the ledger as
        # the reader role, and no other verb takes it (WIRE-B, PLN-4)
        ("== verify-assignment", "--ledger"),
        ("== verify-assignment", "--now"),
        ("== verify-assignment", "--plan-digest"),
        ("== verify-assignment", "--plan-locator"),
        ("== verify-assignment", "--run-id"),
        ("== verify-assignment", "--text-file"),
        ("== verify-assignment", "--ticket"),
    )

    def surface(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(RUNNER.read_text(encoding="utf-8"))
        verbs, pairs = (), set()
        for node in ast.walk(tree):
            if not (isinstance(node, ast.FunctionDef) and node.name == "main"):
                continue
            verbs, pairs = self.walk_parser(node.body, "*", set(), ())
        return verbs, tuple(sorted(pairs))

    def walk_parser(self, statements, gate, pairs, verbs):
        """The flags of `main`, each with the verb it belongs to.

        A `p = sub.add_parser("<verb>")` assignment sets the gate for the
        statements after it (this file's own shape: one block per verb), and an
        `if name == "<verb>":` sets it for its body — so a flag is gated by its
        own verb, never by `*` ("every verb accepts it") unless it really is
        added outside every verb's block.
        """
        for statement in statements:
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                value = statement.value
                if isinstance(statement.targets[0], ast.Name) and \
                        isinstance(value, ast.Call) and \
                        isinstance(value.func, ast.Attribute) and \
                        value.func.attr == "add_parser" and value.args and \
                        isinstance(value.args[0], ast.Constant) and \
                        isinstance(value.args[0].value, str):
                    gate = "== " + value.args[0].value
            if isinstance(statement, ast.For) and \
                    isinstance(statement.target, ast.Name) and \
                    statement.target.id == "name" and \
                    isinstance(statement.iter, ast.Tuple):
                verbs = tuple(e.value for e in statement.iter.elts
                              if isinstance(e, ast.Constant))
                _, pairs = self.walk_parser(statement.body, gate, pairs, verbs)
                continue
            if isinstance(statement, ast.If):
                inner = gate
                test = statement.test
                if isinstance(test, ast.Compare) and \
                        isinstance(test.left, ast.Name) and \
                        test.left.id == "name" and test.comparators:
                    comp = test.comparators[0]
                    sign = "!=" if isinstance(test.ops[0], ast.NotEq) else "=="
                    inner = sign + " " + comp.value
                _, pairs = self.walk_parser(statement.body, inner, pairs, verbs)
                _, pairs = self.walk_parser(statement.orelse, gate, pairs, verbs)
                continue
            for call in ast.walk(statement):
                if isinstance(call, ast.Call) and \
                        isinstance(call.func, ast.Attribute) and \
                        call.func.attr == "add_argument" and call.args and \
                        isinstance(call.args[0], ast.Constant) and \
                        isinstance(call.args[0].value, str) and \
                        call.args[0].value.startswith("--"):
                    pairs.add((gate, call.args[0].value))
        return verbs, pairs

    def test_the_runner_verbs_are_unchanged(self):
        verbs, pairs = self.surface()
        self.assertEqual(verbs, self.GOLDEN_VERBS)
        self.assertEqual(pairs, self.GOLDEN_PAIRS)

    def test_unmanaged_mode_consults_no_assignment(self):
        for path in (RUNNER, DELEGATE):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                warnings.simplefilter("ignore", DeprecationWarning)
                tree = ast.parse(path.read_text(encoding="utf-8"))
            names = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    names.add(node.module or "")
                    names.update(alias.name for alias in node.names)
            self.assertNotIn("assignment", " ".join(sorted(names)),
                             "%s imports the assignment module" % path.name)


COMPLETE_ADAPTER = '''
import interfaces as ifc

View = ifc.FieldView


class Probe:
    # one value and one version per field: the honest twin

    def __init__(self):
        self.fields = {}
        self.notes = {}

    def read_field(self, key, field):
        found = self.fields.get((key, field))
        if found is None:
            return View("", "0")
        return View(found[0], found[1])

    def read_comments(self, key):
        return list(self.notes.get(key, ()))

    def set_field(self, key, field, value, expected_version, intent_key):
        found = self.fields.get((key, field))
        current = "0" if found is None else found[1]
        if current != expected_version:
            raise ifc.InterfaceRefused("FakeFields", "set_field",
                                       ifc.VERSION_CONFLICT, field)
        self.fields[(key, field)] = (value, "v%d" % (len(self.notes) + 1))
        self.notes.setdefault(key, []).append(
            ifc.Comment("c-%d" % (len(self.notes) + 1), "author-1",
                        "2026-12-24T00:00:00", body=value, key=intent_key))
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="field:" + field, read_back=value)
'''

BROKEN_ADAPTER = '''
import interfaces as ifc

View = ifc.FieldView


class Probe:
    # reads a version, writes, then shows another value

    def __init__(self):
        self.value = None
        self.version = "0"
        self.notes = []

    def read_field(self, key, field):
        if self.value is None:
            return View("", "0")
        return View(self.value, self.version)

    def read_comments(self, key):
        return list(self.notes)

    def set_field(self, key, field, value, expected_version, intent_key):
        self.version = "v1"
        self.value = value + "-other"
        self.notes.append(ifc.Comment("c-1", "author-1",
                                      "2026-12-24T00:00:00", body=value,
                                      key=intent_key))
        return ifc.Delivery("read_back", key=intent_key,
                            remote_id="field:" + field, read_back=self.value)
'''


class Cli(unittest.TestCase):
    """The control, as it ships: mint, write, verify, and a second use."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="asgcli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(os.chdir, os.getcwd())

    def adapter(self, body, name="probe_adapter.py"):
        path = self.tmp / name
        path.write_text(body, encoding="utf-8")
        return str(path) + ":Probe"

    def run_cli(self, spec):
        # D7: no key on the command line; the control makes its own
        return subprocess.run([sys.executable, str(CLI), "--probe", TICKET,
                               "--tracker", spec, "--lane", LANE],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))

    def test_the_control_mints_writes_verifies_and_refuses_a_second_use(self):
        done = self.run_cli(self.adapter(COMPLETE_ADAPTER))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["second_use"], ifc.DUPLICATE_EVENT)
        self.assertTrue(report["use_event"])
        self.assertTrue(report["assignment_id"].startswith("asg-"))

    def test_an_adapter_that_keeps_another_value_is_refused(self):
        done = self.run_cli(self.adapter(BROKEN_ADAPTER))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["code"], ifc.VERSION_CONFLICT)
        self.assertIn(assignment.OVERWRITTEN, report["detail"])

    def test_the_entry_point_runs_from_a_relative_path(self):
        done = subprocess.run(
            [sys.executable, "core/assignment.py", "--probe", TICKET,
             "--tracker", "core/tests/fakes/fake_tracker.py:FakeTracker",
             "--lane", LANE],
            capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
