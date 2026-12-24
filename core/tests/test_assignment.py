#!/usr/bin/env python3
"""PLN-4: the assignment is one keyed field write, and it is settled.

What this suite pins (plan line 191, PLN-4; cells "unpublished plan never
dispatched" and "forged or stale assignment refused, unmanaged golden tests
pass"):

  * an assignment is minted only over a plan digest that was *read back*, never
    over a locator and a digest the caller supplies on trust;
  * the assignment reaches the ticket as **one** write of **one** keyed field,
    and the write is read back: the same text on the ticket or no dispatch;
  * a repeat of the same assignment is the same object (the interface is
    idempotent on its key), and a replayed *mint* under a spent key is refused
    by the interface (`DUPLICATE_EVENT`), never applied twice;
  * a lost reply is settled by a lookup under the assignment's own key: found
    means it landed and nothing is repeated; missing means the one repeat is
    made under the **same** key, after the lookup, never blindly and never with
    a second identity;
  * a forged, expired or moved-plan assignment verifies as nothing;
  * the unmanaged `runner.py` verbs are unchanged: its parser's verbs and
    options are a recorded golden, and neither it nor the delegate imports this
    module or consults an assignment.

The tracker here is S-PLN-A's shipped fake (`core/tests/fakes/fake_tracker.py`)
with one wrapper for the two lost-reply shapes; every key and digest is
invented. Databases are created under a temporary directory.

Run: python -m unittest discover -s core/tests -v
"""
import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))
sys.path.insert(0, str(ROOT / "core" / "tests" / "fakes"))   # the fake, by path

import assignment  # noqa: E402
import interfaces as ifc  # noqa: E402
import ledger as ledger_module  # noqa: E402
from fake_tracker import ASSIGNMENT_FIELD, TICKET, FakeTracker  # noqa: E402

CLI = ROOT / "core" / "assignment.py"
RUNNER = ROOT / "harnesses" / "kimi-code" / "runner" / "runner.py"
DELEGATE = ROOT / "harnesses" / "kimi-code" / "delegate" / "delegate.py"

KEY = "not-a-real-key-2f4c9d"      # an invented signer, never a credential
NONCE = "nonce-0001"
DIGEST = "d" * 64
LOCATOR = "comment:1"


def plan(digest=DIGEST, read_back=None, locator=LOCATOR):
    return assignment.VerifiedPlan(locator=locator, digest=digest,
                                   read_back=digest if read_back is None
                                   else read_back)


def minted(**kwargs):
    fields = dict(ticket_key=TICKET, nonce=NONCE, key=KEY, ttl_s=600)
    fields.update(kwargs)
    return assignment.mint(plan(), **fields)


class LostReplyTracker(FakeTracker):
    """The fake, with one field write whose reply was lost on the way back.

    `landed=True` is the dangerous shape: the tracker applied the write and the
    answer never arrived. `landed=False` is a write that never happened.
    """

    def __init__(self, landed=True, times=1):
        FakeTracker.__init__(self)
        self.landed = landed
        self.times = times
        self.attempts = 0

    def set_field(self, key, field, value, intent_key):
        if self.attempts < self.times:
            self.attempts += 1
            if self.landed:
                FakeTracker.set_field(self, key, field, value, intent_key)
            raise RuntimeError("the connection went away after the write")
        return FakeTracker.set_field(self, key, field, value, intent_key)


class Mint(unittest.TestCase):
    def test_a_verified_plan_is_what_mint_binds(self):
        one = minted()
        self.assertEqual(one.ticket_key, TICKET)
        self.assertEqual(one.locator, LOCATOR)
        self.assertEqual(one.digest, DIGEST)
        self.assertEqual(one.nonce, NONCE)
        self.assertLess(one.issued_at, one.expires_at)
        self.assertTrue(one.signature)
        self.assertEqual(one.schema, assignment.SCHEMA)
        self.assertEqual(one.intent_key, "bvh:" + one.assignment_id)
        body = json.loads(one.text())
        self.assertEqual(body["schema"], "arguspilot.assignment/v1")
        self.assertEqual(body["digest"], DIGEST)

    def test_no_assignment_without_a_verified_plan(self):
        # the draft's row 2: mint over the ledger's last row instead of a
        # read-back is not an assignment
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.mint(plan(read_back="e" * 64), ticket_key=TICKET,
                            nonce=NONCE, key=KEY)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)
        self.assertIn("reads back", str(caught.exception))
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.mint(plan(read_back=""), ticket_key=TICKET,
                            nonce=NONCE, key=KEY)
        self.assertEqual(caught.exception.code, ifc.POLICY_REFUSED)

    def test_a_plan_record_that_is_not_one_is_refused(self):
        for value in (None, {"digest": DIGEST}, "d" * 64):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                assignment.mint(value, ticket_key=TICKET, nonce=NONCE, key=KEY)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_missing_signer_or_subject_is_refused(self):
        for kwargs in ({"key": ""}, {"nonce": ""}, {"ticket_key": ""},
                       {"ttl_s": 0}, {"ttl_s": "600"}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                minted(**kwargs)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_thing_that_is_not_a_tracker_is_refused(self):
        class NotATracker(object):
            def set_field(self, *args):
                return None

        one = minted()
        for adapter, call in ((None, "write"), (NotATracker(), "write"),
                              (object(), "verify")):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                if call == "write":
                    assignment.write(adapter, one, field=ASSIGNMENT_FIELD)
                else:
                    assignment.verify(adapter, one, key=KEY)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_a_now_that_is_not_a_time_is_refused(self):
        tracker = FakeTracker()
        one = minted()
        assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        for moment in ("soon", True, None if False else [1]):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                assignment.verify(tracker, one, key=KEY, now=moment)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_an_assignment_that_is_not_one_is_refused(self):
        for value in (None, "asg-1", {"assignment_id": "asg-1"}):
            with self.assertRaises(ifc.InterfaceRefused) as caught:
                assignment.write(FakeTracker(), value, field=ASSIGNMENT_FIELD)
            self.assertEqual(caught.exception.code, ifc.ARGUMENT_MISSING)

    def test_two_signers_make_two_assignments(self):
        one = minted()
        two = minted(key=KEY + "-other")
        self.assertNotEqual(one.signature, two.signature)


class Write(unittest.TestCase):
    def test_one_keyed_field_write_with_its_read_back(self):
        tracker = FakeTracker()
        one = minted()
        wrote = assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        self.assertEqual(wrote.state, "read_back")
        self.assertEqual(wrote.read_back, one.text())
        self.assertEqual(list(tracker.fields.values()),
                         [(TICKET, ASSIGNMENT_FIELD, one.text())])

    def test_the_same_assignment_twice_is_one_object(self):
        tracker = FakeTracker()
        one = minted()
        first = assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        again = assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        self.assertEqual(again.remote_id, first.remote_id)
        self.assertEqual(len(tracker.fields), 1)

    def test_a_second_value_under_a_spent_key_is_refused(self):
        # the replay: a second mint under the same nonce carries another expiry
        # (or, here, another plan) and the interface refuses the second write
        tracker = FakeTracker()
        first = minted()
        assignment.write(tracker, first, field=ASSIGNMENT_FIELD)
        # the same assignment minted again later: one key, another expiry
        other = assignment.mint(plan(), ticket_key=TICKET, nonce=NONCE,
                                key=KEY, ttl_s=600, clock=lambda: 2)
        self.assertEqual(other.intent_key, first.intent_key)
        self.assertNotEqual(other.text(), first.text())
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(tracker, other, field=ASSIGNMENT_FIELD)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)
        self.assertEqual(len(tracker.fields), 1)

    def test_a_lost_reply_that_landed_is_settled_and_not_repeated(self):
        tracker = LostReplyTracker(landed=True)
        one = minted()
        wrote = assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        self.assertEqual(wrote.state, "settled")
        self.assertEqual(tracker.attempts, 1)
        self.assertEqual(len(tracker.fields), 1)
        found = tracker.lookup_by_key(one.intent_key)
        self.assertEqual(found.remote_id, wrote.remote_id)

    def test_a_reply_that_never_landed_is_repeated_once_under_the_same_key(self):
        tracker = LostReplyTracker(landed=False)
        one = minted()
        wrote = assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        self.assertEqual(wrote.state, "read_back")
        self.assertEqual(tracker.attempts, 1)
        self.assertEqual(list(tracker.fields), [one.intent_key])
        self.assertEqual(len(tracker.fields), 1)

    def test_a_second_lost_reply_is_not_a_third_attempt(self):
        tracker = LostReplyTracker(landed=False, times=2)
        one = minted()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertEqual(tracker.attempts, 2)
        self.assertEqual(tracker.fields, {})

    def test_an_outcome_nobody_can_show_is_not_settled(self):
        # the write's reply is lost and the lookup cannot say either way: the
        # write is not repeated, because nobody knows whether it landed
        class Unreadable(LostReplyTracker):
            def lookup_by_key(self, intent_key):
                raise ifc.InterfaceRefused("TrackerAdapter", "lookup_by_key",
                                           ifc.ADAPTER_UNKNOWN, "502")

        tracker = Unreadable(landed=True)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(tracker, minted(), field=ASSIGNMENT_FIELD)
        self.assertEqual(caught.exception.code, ifc.ADAPTER_UNKNOWN)
        self.assertIn("cannot say whether", str(caught.exception))
        self.assertEqual(tracker.attempts, 1)

    def test_the_default_clock_mints_a_usable_assignment(self):
        # as it ships: no clock injected, the real one, and the assignment
        # verifies the moment it is written
        tracker = FakeTracker()
        one = assignment.mint(plan(), ticket_key=TICKET, nonce=NONCE, key=KEY)
        assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        checked = assignment.verify(tracker, one, key=KEY)
        self.assertEqual(checked.assignment_id, one.assignment_id)

    def test_a_ticket_that_holds_another_text_is_not_a_write(self):
        class Rewriter(FakeTracker):
            def set_field(self, key, field, value, intent_key):
                FakeTracker.set_field(self, key, field, value, intent_key)
                return ifc.Delivery("written", key=intent_key,
                                    remote_id="field:%s:%s" % (key, field),
                                    read_back="something else")

        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(Rewriter(), minted(), field=ASSIGNMENT_FIELD)
        self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED)
        self.assertIn("reads back", str(caught.exception))

    def test_a_field_the_adapter_will_not_write_is_named(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(FakeTracker(), minted(), field="not-a-field")
        self.assertEqual(caught.exception.code, ifc.ADAPTER_REFUSED)
        self.assertIn("not-a-field", str(caught.exception))


class Verify(unittest.TestCase):
    def written(self, tracker=None, one=None):
        tracker = tracker or FakeTracker()
        one = one or minted()
        assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        return tracker, one

    def test_the_minted_assignment_verifies(self):
        tracker, one = self.written()
        checked = assignment.verify(tracker, one, key=KEY)
        self.assertEqual(checked.assignment_id, one.assignment_id)
        self.assertEqual(checked.intent_key, one.intent_key)

    def test_a_forged_expired_or_replayed_assignment_is_refused(self):
        tracker, one = self.written()
        forged = replace(one, digest="e" * 64)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(tracker, forged, key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("signature", str(caught.exception))

        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(tracker, one, key=KEY,
                              now=assignment.parse_time(one.expires_at))
        self.assertEqual(caught.exception.code, ifc.GRANT_EXPIRED)
        self.assertIn(one.expires_at, str(caught.exception))

        # replayed: the same nonce minted again — the interface spent the key, so
        # the replay is refused where the write happens, and a verify of the new
        # text is a verify of something that is not on the ticket
        other = assignment.mint(plan(), ticket_key=TICKET, nonce=NONCE,
                                key=KEY, ttl_s=600, clock=lambda: 2)
        self.assertEqual(other.intent_key, one.intent_key)
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.write(tracker, other, field=ASSIGNMENT_FIELD)
        self.assertEqual(caught.exception.code, ifc.DUPLICATE_EVENT)

    def test_an_assignment_that_is_not_on_the_ticket_is_refused(self):
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(FakeTracker(), minted(), key=KEY)
        self.assertEqual(caught.exception.code, ifc.GRANT_MISSING)
        self.assertIn("not", str(caught.exception))

    def test_a_moved_plan_digest_is_refused(self):
        tracker, one = self.written()
        with self.assertRaises(ifc.InterfaceRefused) as caught:
            assignment.verify(tracker, one, key=KEY,
                              plan=plan(digest="e" * 64))
        self.assertEqual(caught.exception.code, ifc.VERSION_CONFLICT)
        self.assertIn(one.assignment_id, str(caught.exception))
        checked = assignment.verify(tracker, one, key=KEY, plan=plan())
        self.assertEqual(checked.digest, DIGEST)

    def test_the_record_is_one_event_in_a_real_ledger(self):
        # ordinary use, with the real store: one control.db, one mint, one
        # write, one verify, one decision event read back
        root = Path(tempfile.mkdtemp(prefix="asg-"))
        self.addCleanup(shutil.rmtree, root, True)
        store = ledger_module.Ledger.create(root / "control.db")
        self.addCleanup(store.close)
        tracker = FakeTracker()
        one = minted()
        assignment.write(tracker, one, field=ASSIGNMENT_FIELD)
        checked = assignment.verify(tracker, one, key=KEY)
        row = assignment.record(store, store.connection(), checked,
                                project_id="proj-fixture",
                                at="2026-12-24T00:00:00")
        self.assertEqual(row["schema"], assignment.SCHEMA)
        self.assertEqual(row["assignment_id"], one.assignment_id)
        events = store.events("assignment", one.assignment_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "decision")
        self.assertEqual(events[0].payload["intent_key"], one.intent_key)
        self.assertEqual(events[0].payload["digest"], DIGEST)
        self.assertEqual(events[0].event_id, row["event_id"])


class Unmanaged(unittest.TestCase):
    """The unmanaged verbs are untouched: a golden of the CLI surface."""

    GOLDEN_VERBS = ("lane", "init", "dispatch", "verify", "accept", "record",
                    "status")
    # (gate, option): the gate is the `if name ...` a parser's flag sits behind,
    # so a flag that moves to another verb is a different entry.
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
        # runner.py carries a legacy "\D" in a docstring: the parse warns, the
        # text is not this lane's to change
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


class Cli(unittest.TestCase):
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
                               "--tracker", spec],
                              capture_output=True, text=True, timeout=120,
                              cwd=str(self.tmp))

    def test_the_shipped_fake_refuses_the_replay(self):
        spec = str(ROOT / "core" / "tests" / "fakes" / "fake_tracker.py") + \
            ":FakeTracker"
        done = self.run_cli(spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["objects"], 1)
        self.assertEqual(report["refused"], ifc.DUPLICATE_EVENT)

    def test_an_adapter_that_applies_the_replay_twice_is_refused(self):
        # one object per key -- so the idempotent repeat is fine -- and the
        # second *value* under that key lands, which is the replay
        spec = self.adapter(
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "import interfaces as ifc\n"
            "\n"
            "\n"
            "class Probe:\n"
            "    \"\"\"One object per key; the latest value wins.\"\"\"\n"
            "\n"
            "    def __init__(self):\n"
            "        self.stored = {}\n"
            "\n"
            "    def set_field(self, key, field, value, intent_key):\n"
            "        self.stored[intent_key] = value\n"
            "        return ifc.Delivery('read_back', key=intent_key,\n"
            "                             remote_id='obj-' + field,\n"
            "                             read_back=value)\n"
            "\n"
            "    def lookup_by_key(self, intent_key):\n"
            "        if intent_key not in self.stored:\n"
            "            raise ifc.InterfaceRefused('TrackerAdapter',\n"
            "                                       'lookup_by_key',\n"
            "                                       ifc.KEY_LOOKUP_MISSING,\n"
            "                                       intent_key)\n"
            "        return ifc.Found(intent_key, 'obj-assignment', 'field')\n"
            % str(ROOT / "core"))
        done = self.run_cli(spec)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertFalse(report["ok"], report)
        self.assertEqual(report["code"], ifc.POLICY_REFUSED)
        self.assertIn("replayed write was applied", report["detail"])

    def test_the_entry_point_runs_from_a_relative_path(self):
        # as it ships: a relative spec, the default clock, no injected stand-in
        done = subprocess.run(
            [sys.executable, "core/assignment.py", "--probe", TICKET,
             "--tracker", "core/tests/fakes/fake_tracker.py:FakeTracker"],
            capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(json.loads(done.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
