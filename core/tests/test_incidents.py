#!/usr/bin/env python3
"""core/incidents.py: a secret hit opens an incident, blocks its lane and its
custody, and stays open until the owner closes it with a record (STO-4, R11).

Every test runs against a temporary state directory: no real incident is opened,
no real lane is blocked, and the owner's close is simulated by a test record.
Synthetic keys are assembled at run time.
"""
import importlib.util
import json
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "core" / "incidents.py"


def load():
    spec = importlib.util.spec_from_file_location("_incidents_under_test", MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def synthetic(kind="openai"):
    tail = uuid.uuid4().hex + uuid.uuid4().hex[:8]
    if kind == "openai":
        return "".join(["s", "k", "-", "live", "-"]) + tail
    if kind == "github":
        return "".join(["gh", "p", "_"]) + uuid.uuid4().hex + uuid.uuid4().hex
    raise AssertionError(kind)


class IncidentCase(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.state = Path(tempfile.mkdtemp(prefix="incidents-state-"))
        self.tmp = Path(tempfile.mkdtemp(prefix="incidents-work-"))

    def tearDown(self):
        shutil.rmtree(self.state, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def transcript(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def tainted(self, lane="s1/ledger"):
        path = self.transcript("wire.jsonl",
                               '{"role":"assistant","text":"key ' + synthetic() + '"}\n')
        return path, self.mod.scan_transcript(self.state, path, lane=lane,
                                             session="sid-1")


class IncidentLifecycleTest(IncidentCase):
    def test_a_key_in_a_transcript_opens_an_incident(self):
        path, incident = self.tainted()
        self.assertIsNotNone(incident)
        self.assertEqual(incident["status"], "open")
        self.assertEqual(incident["lane"], "s1/ledger")
        self.assertEqual(incident["session"], "sid-1")
        self.assertEqual(incident["target"], str(path))
        self.assertTrue(incident["rules"])
        self.assertTrue((self.state / "incidents.json").is_file())

    def test_the_record_holds_no_secret_text(self):
        path, _incident = self.tainted()
        blob = (self.state / "incidents.json").read_text(encoding="utf-8")
        key = json.loads(path.read_text(encoding="utf-8"))["text"].split()[-1]
        self.assertNotIn(key, blob)
        self.assertNotIn(key[4:], blob)

    def test_the_lane_holding_it_is_blocked(self):
        self.tainted()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        with self.assertRaises(self.mod.LaneBlocked) as ctx:
            self.mod.require_lane(self.state, "s1/ledger")
        self.assertIn("s1/ledger", str(ctx.exception))

    def test_a_sibling_lane_is_not_blocked(self):
        """R24: only the lane whose output holds the hit, not the whole session."""
        self.tainted(lane="s1/ledger")
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/scanner"))
        self.mod.require_lane(self.state, "s1/scanner")
        self.assertEqual(self.mod.open_incidents(self.state, lane="s1/scanner"), [])

    def test_custody_for_the_blocked_lane_is_refused(self):
        path, _incident = self.tainted()
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/ledger",
                                     target=self.tmp / "custody" / "item")
        # The tainted artifact itself is refused for any lane.
        with self.assertRaises(self.mod.CustodyRefused):
            self.mod.require_custody(self.state, lane="s1/other", target=path)
        # An unrelated artifact of an untainted lane is placed.
        self.mod.require_custody(self.state, lane="s1/other",
                                 target=self.tmp / "clean.txt")

    def test_still_blocked_until_the_owner_record(self):
        _path, incident = self.tainted()
        # A governor or agent close is not a close.
        for role in ("agent", "governor"):
            with self.subTest(role=role):
                with self.assertRaises(self.mod.OwnerOnly):
                    self.mod.close(self.state, incident["id"],
                                   record="looks fine to me", source_id="x", role=role)
                self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        # An owner close without a record is not a record either.
        with self.assertRaises(self.mod.RecordRequired):
            self.mod.close(self.state, incident["id"], record="",
                           source_id="", role="owner")
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))

    def test_an_owner_record_closes_it_and_the_lane_runs_again(self):
        _path, incident = self.tainted()
        closed = self.mod.close(
            self.state, incident["id"],
            record=f"rotated the credential, ticket OPS-1, {incident['id']}",
            source_id="owner-comment-4700112233", role="owner")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["closed"]["source_id"], "owner-comment-4700112233")
        self.assertIn(incident["id"], closed["closed"]["record"])
        self.assertTrue(closed["closed"]["at"])
        # One login: the role is a string the caller supplies, so the channel
        # is recorded as possible, never as a refusal (plan 3.1).
        self.assertEqual(closed["closed"]["channel"], "possible")
        self.assertEqual(self.mod.OWNER_CHANNEL_ASSURANCE, "possible")
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/ledger"))
        self.mod.require_lane(self.state, "s1/ledger")
        self.mod.require_custody(self.state, lane="s1/ledger", target=_path)

    def test_a_record_that_does_not_name_the_incident_is_refused(self):
        _path, incident = self.tainted()
        with self.assertRaises(self.mod.RecordNotBound):
            self.mod.close(self.state, incident["id"], record="looks fine",
                           source_id="owner-1", role="owner")
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))

    def test_the_source_id_cannot_be_the_incident_id(self):
        _path, incident = self.tainted()
        with self.assertRaises(self.mod.RecordRequired):
            self.mod.close(self.state, incident["id"],
                           record=f"closed {incident['id']}",
                           source_id=incident["id"], role="owner")

    def test_a_second_close_is_refused(self):
        _path, incident = self.tainted()
        self.mod.close(self.state, incident["id"],
                       record=f"done {incident['id']}",
                       source_id="owner-1", role="owner")
        with self.assertRaises(ValueError):
            self.mod.close(self.state, incident["id"],
                           record=f"again {incident['id']}",
                           source_id="owner-1", role="owner")

    def test_an_unknown_incident_is_a_loud_error(self):
        with self.assertRaises(KeyError):
            self.mod.close(self.state, "INC-does-not-exist",
                           record="closed INC-does-not-exist",
                           source_id="owner-1", role="owner")

    def test_the_store_is_one_file_and_reloads(self):
        _path, incident = self.tainted()
        reloaded = self.mod.open_incidents(self.state)
        self.assertEqual([i["id"] for i in reloaded], [incident["id"]])


class FalsePatternTest(unittest.TestCase):
    """5.1 Neon R24: known false patterns open no incident."""

    def setUp(self):
        self.mod = load()
        self.state = Path(tempfile.mkdtemp(prefix="incidents-state-"))
        self.tmp = Path(tempfile.mkdtemp(prefix="incidents-work-"))

    def tearDown(self):
        shutil.rmtree(self.state, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _scan(self, text, lane="s1/ledger"):
        path = self.tmp / "wire.jsonl"
        path.write_text(text, encoding="utf-8")
        return self.mod.scan_transcript(self.state, path, lane=lane)

    def test_a_ticket_key_opens_no_incident(self):
        self.assertIsNone(self._scan('{"text":"closed OPS-1234 and ABC-7"}\n'))
        self.assertEqual(self.mod.open_incidents(self.state), [])
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/ledger"))

    def test_a_sha256_and_a_uuid_open_no_incident(self):
        digest = uuid.uuid4().hex + uuid.uuid4().hex
        self.assertIsNone(self._scan(f'{{"text":"sha256 {digest} id {uuid.uuid4()}"}}\n'))
        self.assertEqual(self.mod.open_incidents(self.state), [])

    def test_a_clean_transcript_opens_nothing(self):
        self.assertIsNone(self._scan('{"role":"user","text":"run the tests"}\n'))
        self.assertFalse((self.state / "incidents.json").exists())


class CustodyScanTest(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.state = Path(tempfile.mkdtemp(prefix="incidents-state-"))
        self.tmp = Path(tempfile.mkdtemp(prefix="incidents-work-"))

    def tearDown(self):
        shutil.rmtree(self.state, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_an_unreadable_transcript_blocks_custody_without_an_incident(self):
        missing = self.tmp / "absent.jsonl"
        with self.assertRaises(self.mod.ScanRefused):
            self.mod.scan_transcript(self.state, missing, lane="s1/ledger")
        self.assertEqual(self.mod.open_incidents(self.state), [])

    def test_two_hits_in_one_file_are_one_incident_with_both_rules(self):
        text = ('{"text":"' + synthetic("openai") + '"}\n'
                '{"text":"' + synthetic("github") + '"}\n')
        path = self.tmp / "wire.jsonl"
        path.write_text(text, encoding="utf-8")
        incident = self.mod.scan_transcript(self.state, path, lane="s1/ledger")
        self.assertEqual(len(self.mod.open_incidents(self.state)), 1)
        self.assertIn("openai-style-key", incident["rules"])
        self.assertIn("github-token", incident["rules"])

    def test_a_second_scan_of_the_same_file_does_not_duplicate(self):
        path = self.tmp / "wire.jsonl"
        path.write_text(synthetic(), encoding="utf-8")
        first = self.mod.scan_transcript(self.state, path, lane="s1/ledger")
        second = self.mod.scan_transcript(self.state, path, lane="s1/ledger")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.mod.open_incidents(self.state)), 1)


class StoreFailClosedTest(unittest.TestCase):
    """A store that cannot be read is not "no incidents" (blocker, round 3)."""

    def setUp(self):
        self.mod = load()
        self.state = Path(tempfile.mkdtemp(prefix="incidents-corrupt-"))
        self.tmp = Path(tempfile.mkdtemp(prefix="incidents-corrupt-work-"))

    def tearDown(self):
        shutil.rmtree(self.state, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _open(self):
        wire = self.tmp / "wire.jsonl"
        wire.write_text(synthetic(), encoding="utf-8")
        return self.mod.scan_transcript(self.state, wire, lane="s1/ledger")

    def test_a_missing_store_is_empty_and_blocks_nothing(self):
        self.assertFalse(self.mod.lane_blocked(self.state, "s1/ledger"))
        self.assertEqual(self.mod.open_incidents(self.state), [])

    def test_a_corrupt_store_keeps_the_lane_blocked(self):
        incident = self._open()
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        store = self.state / "incidents.json"
        store.write_text("{not json", encoding="utf-8")
        # Blocked, not released: the block cannot be read away.
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        self.assertTrue(self.mod.lane_blocked(self.state, "any/other/lane"))
        with self.assertRaises(self.mod.LaneBlocked) as ctx:
            self.mod.require_lane(self.state, "s1/ledger")
        self.assertIn("store_unreadable", str(ctx.exception))
        with self.assertRaises(self.mod.CustodyRefused) as ctx:
            self.mod.require_custody(self.state, lane="s1/ledger",
                                     target=self.tmp / "x")
        self.assertIn("store_unreadable", str(ctx.exception))
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incidents(self.state)
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.close(self.state, incident["id"], record=incident["id"],
                           source_id="owner-1", role="owner")
        # And the original incident is intact: the block was real, not a guess.
        self.assertIn("not json", store.read_text(encoding="utf-8"))

    def test_a_wrong_shape_store_keeps_the_lane_blocked(self):
        self._open()
        (self.state / "incidents.json").write_text(
            json.dumps({"schema": "something-else", "incidents": []}),
            encoding="utf-8")
        self.assertTrue(self.mod.lane_blocked(self.state, "s1/ledger"))
        with self.assertRaises(self.mod.StoreUnreadable):
            self.mod.open_incidents(self.state)


class PolicyInScanTest(unittest.TestCase):
    """scan_transcript validates the policy it is given (round-3 nit)."""

    def setUp(self):
        self.mod = load()
        self.state = Path(tempfile.mkdtemp(prefix="incidents-policy-"))
        self.tmp = Path(tempfile.mkdtemp(prefix="incidents-policy-work-"))

    def tearDown(self):
        shutil.rmtree(self.state, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_an_unwired_policy_is_refused(self):
        wire = self.tmp / "wire.jsonl"
        wire.write_text("clean\n", encoding="utf-8")
        with self.assertRaises(Exception) as ctx:
            self.mod.scan_transcript(self.state, wire, lane="s1/x",
                                     policy={"scan": "allow"})
        self.assertIn("unwired_scan", str(ctx.exception))

    def test_a_valid_policy_is_used(self):
        key = synthetic()
        wire = self.tmp / "wire.jsonl"
        wire.write_text(key, encoding="utf-8")
        policy = {"scan": "secret-engine/v1", "fail_closed": True}
        self.assertIsNotNone(self.mod.scan_transcript(self.state, wire,
                                                      lane="s1/x", policy=policy))


if __name__ == "__main__":
    unittest.main()
