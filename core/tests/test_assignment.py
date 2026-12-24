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
                  plan_locator=LOCATOR, plan_digest=DIGEST, now=NOW + 30)
    fields.update(over)
    return assignment.Expected(**fields)


def minted(**over):
    fields = dict(binding=Binding(), ticket_key=TICKET, lane=LANE, run_id=RUN,
                  request_id="req-0001", nonce=NONCE, key=KEY, ttl_s=600,
                  clock=lambda: NOW)
    fields.update(over)
    return assignment.mint(**fields)


class _Store(unittest.TestCase):
    """A real control.db, the real gate, the real writer, a fake tracker."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="asgw-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        conn = state_schema.open_control(self.root / "control.db", create=True)
        (self.root / "incidents.json").write_text(
            json.dumps({"schema": "bvh.incidents/v1", "incidents": []}),
            encoding="utf-8")
        incidents_migrate.import_json(conn)
        conn.close()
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
        one = minted()
        first = assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        self.assertEqual(first.state, "confirmed")
        self.assertEqual(first.read_back, one.text())
        self.assertEqual(self.tracker.fields[(TICKET, FIELD)][0], one.text())
        rows = self.intents()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["key"], one.intent_key)
        self.assertEqual(rows[0]["kind"], assignment.FIELD_WRITE)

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
            assignment.write(self.writer, adapter, minted(), now=NOW + 30)
        self.assertIn(caught.exception.code,
                      (ifc.VERSION_CONFLICT, ifc.ADAPTER_UNKNOWN))
        self.assertEqual(moving.fields[(TICKET, FIELD)][0], "someone else")

    def test_the_same_assignment_twice_is_one_intent(self):
        one = minted()
        first = assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        again = assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        self.assertEqual(again.intent_key, first.intent_key)
        self.assertEqual(len(self.intents()), 1)
        self.assertEqual(len(self.tracker.fields), 1)

    def test_a_second_body_under_a_spent_key_is_refused(self):
        first = minted()
        assignment.write(self.writer, self.adapter, first, now=NOW + 30)
        other = minted(clock=lambda: NOW + 5)
        self.assertEqual(other.intent_key, first.intent_key)
        self.assertNotEqual(other.text(), first.text())
        with self.assertRaises(remote_writes.RemoteWriteRefused) as caught:
            assignment.write(self.writer, self.adapter, other, now=NOW + 30)
        self.assertEqual(caught.exception.code, ifc.REQUEST_ID_REUSED)

    def test_an_overwritten_assignment_is_not_ours(self):
        self.tracker.replace_after_write = True
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(self.writer, self.adapter, minted(), now=NOW + 30)
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)
        self.assertIn(assignment.OVERWRITTEN, str(caught.exception))

    def test_an_expired_assignment_is_not_written(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(self.writer, self.adapter, minted(),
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
                             minted(), now=NOW + 30)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("not settled", str(caught.exception))

    def test_a_field_without_a_version_cannot_be_written_over(self):
        class NoVersion(FakeFields):
            def read_field(self, key, field):
                return View("something", "")

        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(self.writer, self.gate.gated_tracker(NoVersion()),
                             minted(), now=NOW + 30)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("version", str(caught.exception))


class Verify(_Store):
    def written(self, one=None, **over):
        one = one or minted()
        assignment.write(self.writer, self.adapter, one, now=NOW + 30)
        return one

    def test_the_assignment_on_the_field_verifies(self):
        one = self.written()
        checked = assignment.verify(self.adapter, expected(), key=KEY)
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
            assignment.verify(self.adapter, expected(), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("signature", str(caught.exception))

    def test_an_older_assignment_is_refused(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(run_id="run-0002"), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("run_id", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(ticket_key="PROJ-2"),
                              key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(lane="s1/other"), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)

    def test_a_moved_plan_is_refused_in_locator_and_digest(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(plan_locator="comment:2"),
                              key=KEY)
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)
        self.assertIn("locator", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(plan_digest="e" * 64),
                              key=KEY)
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)
        self.assertIn("digest", str(caught.exception))

    def test_a_clock_that_went_back_is_refused(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(now=NOW - 10), key=KEY)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("issued", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter,
                              expected(now=NOW + 1,
                                       not_before="2026-12-24T00:00:00"),
                              key=KEY)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("went back", str(caught.exception))

    def test_an_expired_assignment_is_refused(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(now=NOW + 600), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_EXPIRED)

    def test_a_field_that_holds_nothing_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("holds nothing", str(caught.exception))

    def test_a_nan_now_is_refused(self):
        self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(self.adapter, expected(now=float("nan")), key=KEY)
        self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_nothing_about_the_expectation_is_optional(self):
        for over in ({"ticket_key": ""}, {"lane": ""}, {"run_id": ""},
                     {"plan_locator": ""}, {"plan_digest": ""}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                assignment.verify(self.adapter, expected(**over), key=KEY)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Use(_Store):
    def used(self, one, **over):
        fields = dict(project_id="proj-fixture", run_id=RUN,
                      at="2026-12-24T00:00:00")
        fields.update(over)
        return assignment.use(self.ledger, self.ledger.connection(), one,
                              **fields)

    def test_one_use_ever(self):
        one = minted()
        row = self.used(one)
        self.assertEqual(row["event_id"], "assignment-used-" + hashlib.sha256(
            NONCE.encode("utf-8")).hexdigest()[:24])
        for over in ({}, {"project_id": "proj-other"},
                     {"run_id": "run-other"}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.used(one, **over)
            self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
            self.assertIn(one.assignment_id, str(caught.exception))
        rows = self.ledger.events(assignment.USE_ENTITY, one.assignment_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].payload["run_id"], RUN)

    def test_a_use_without_a_subject_is_refused(self):
        for over in ({"project_id": ""}, {"run_id": ""}, {"at": ""}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                self.used(minted(), **over)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)


class Unmanaged(unittest.TestCase):
    """The unmanaged verbs are untouched: a golden of the CLI surface."""

    GOLDEN_VERBS = ("lane", "init", "dispatch", "verify", "accept", "record",
                    "status")
    GOLDEN_PAIRS = (
        ("!= lane", "--state-dir"), ("!= lane", "--workspace"),
        ("!= status", "--task"), ("*", "--ack"), ("*", "--delegate"),
        ("*", "--state-dir"), ("*", "--task"), ("*", "--workspace"),
        ("== accept", "--allow-detached-payload"),
        ("== accept", "--allow-nondiscriminating"),
        ("== accept", "--allow-zero-dispatch"),
        ("== dispatch", "--agent-map"), ("== dispatch", "--delegate"),
        ("== dispatch", "--reset-provider-gate"), ("== init", "--reinit"),
        ("== record", "--pricing"), ("== record", "--wire"),
    )

    def surface(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(RUNNER.read_text(encoding="utf-8"))
        parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[id(child)] = node
        verbs, pairs = (), []
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name != "main":
                continue
            for inner in ast.walk(node):
                if isinstance(inner, ast.For) and \
                        isinstance(inner.target, ast.Name) and \
                        inner.target.id == "name" and \
                        isinstance(inner.iter, ast.Tuple):
                    verbs = tuple(e.value for e in inner.iter.elts
                                  if isinstance(e, ast.Constant))
                if not (isinstance(inner, ast.Call) and
                        isinstance(inner.func, ast.Attribute) and
                        inner.func.attr == "add_argument" and inner.args and
                        isinstance(inner.args[0], ast.Constant) and
                        isinstance(inner.args[0].value, str) and
                        inner.args[0].value.startswith("--")):
                    continue
                gate, here = "*", inner
                while id(here) in parents:
                    here = parents[id(here)]
                    if isinstance(here, ast.If) and \
                            isinstance(here.test, ast.Compare) and \
                            isinstance(here.test.left, ast.Name) and \
                            here.test.left.id == "name":
                        comp = here.test.comparators[0]
                        sign = "!=" if isinstance(here.test.ops[0], ast.NotEq) \
                            else "=="
                        gate = sign + " " + comp.value
                        break
                pairs.append((gate, inner.args[0].value))
        return verbs, tuple(sorted(pairs))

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
        return subprocess.run([sys.executable, str(CLI), "--probe", TICKET,
                               "--tracker", spec, "--lane", LANE,
                               "--key", KEY],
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
             "--lane", LANE, "--key", KEY],
            capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
