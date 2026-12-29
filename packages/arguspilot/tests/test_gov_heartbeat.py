#!/usr/bin/env python3
"""S7b-1's repairs, red before they were made.

Two defects the smoke found, each with the unit test that fails on the code
before the repair (the red proofs are `lanes/s1/S7b-1-red-*.log`):

* **the shipped governor wrote no heartbeat.** `tick._heartbeat` asked the
  `heartbeat` seam and nothing in a shipped process registers one, so every tick
  returned `{"state": "not_installed"}`, `state/heartbeat.jsonl` never existed,
  and `gov.deadman.decide` answered `governor_unknown` for a governor that was
  running perfectly — the dead-man's page would fire on a healthy governor and
  could never fire for a stale one on evidence. The repair is the governor's own
  line at the end of a completed tick (`deadman.write_heartbeat`), still
  overridden by a registered seam.
* **the `fake` adapter family could not be driven from outside the process.**
  It always started `fake_host.FakeHost` inside the governor and always used the
  in-memory `StrictTracker`, so a killed governor took its host's sessions and
  its "remote" comments with it: "one live session per lane" and "no second
  remote write for one key" could not be shown across a kill at all. The repair
  is two optional config keys (`fake_host`, `fake_tracker`) and a session-lease
  TTL (`host_ttl_seconds`), all absent by default.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_gov_heartbeat.py" -v
"""
import hashlib
import json
import os
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import adapters  # noqa: E402
import deadman  # noqa: E402
import durable_tracker  # noqa: E402
import fake_host  # noqa: E402
import host_instances  # noqa: E402
import interfaces as ifc  # noqa: E402
import tick  # noqa: E402


class Killed(BaseException):
    """An injected death, as a real kill is: not an `Exception`."""


class Heartbeat(GovCase):
    """GOV-1: the heartbeat exists, and only for a tick that completed."""

    def test_a_completed_tick_leaves_a_heartbeat_the_deadman_reads(self):
        governor = self.governor()
        report = self.tick(governor)
        path = deadman.heartbeat_path(self.roots.state)
        self.assertTrue(path.is_file(), "a completed tick wrote no heartbeat")
        record, status = deadman.read_heartbeat(path)
        self.assertEqual(status, "ok", (record, status))
        self.assertGreater(int(record.get("pid") or 0), 0)
        self.assertEqual(record.get("stage"), "tick_complete")
        self.assertEqual(int(record.get("tick")), int(report.tick))
        decision = deadman.decide(record, status, time.time())
        self.assertIsNone(decision["page"], decision)

    def test_a_tick_killed_before_it_completed_writes_no_heartbeat(self):
        governor = self.governor()
        self.tick(governor)
        path = deadman.heartbeat_path(self.roots.state)
        before = path.read_text(encoding="utf-8").count("\n")
        real = governor._publish

        def die():
            real()
            raise Killed("after publish")

        governor._publish = die
        with self.assertRaises(Killed):
            self.tick(governor)
        after = path.read_text(encoding="utf-8").count("\n")
        self.assertEqual(after, before,
                         "a tick that never finished wrote a heartbeat")
        record, status = deadman.read_heartbeat(path)
        decision = deadman.decide(record, status, record["epoch"] +
                                  deadman.STALE_AFTER_S + 60)
        self.assertEqual(decision["page"], deadman.PAGE_STALE, decision)

    def test_a_registered_seam_still_answers_and_writes_no_line(self):
        import gov
        gov.register("heartbeat", lambda report: {"state": "hook",
                                                  "tick": report.tick})
        try:
            governor = self.governor()
            report = self.tick(governor)
        finally:
            gov.register("heartbeat", None)
        self.assertEqual(report.heartbeat["state"], "hook")
        self.assertFalse(deadman.heartbeat_path(self.roots.state).exists(),
                         "the seam's tick also wrote the governor's own line")

    def test_a_held_heartbeat_file_is_named_and_never_fails_the_tick(self):
        """J3: a beat that cannot be written names itself; the tick completes."""
        from scenario_machine import _hold_open
        governor = self.governor()
        path = deadman.heartbeat_path(self.roots.state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
        held = _hold_open(path)
        try:
            report = self.tick(governor)
        finally:
            held.close()
        local = (report.heartbeat or {}).get("local") or {}
        self.assertEqual(local.get("state"), "not_written", report.heartbeat)
        self.assertTrue([one for one in report.named
                         if one.get("heartbeat") == "local"],
                        "the held heartbeat was not named: %r" % (report.named,))
        self.assertTrue(gov_kit.events(self.conn, "tick"),
                        "the tick wrote no record")


class DurableTrackerCase(GovCase):
    """One comment for one key, in a file, across two processes."""

    def test_a_second_instance_sees_the_first_one_s_comment(self):
        path = self.roots.tmp / "tracker.json"
        first = durable_tracker.JsonTracker(path)
        delivery = first.comment("PROJ-1", "the body\nBvh-Intent: k-1", "k-1")
        second = durable_tracker.JsonTracker(path)
        again = second.comment("PROJ-1", "the body\nBvh-Intent: k-1", "k-1")
        self.assertEqual(again.remote_id, delivery.remote_id)
        self.assertEqual(len(second.comment_rows("PROJ-1")), 1)
        found = second.lookup_by_key("k-1")
        self.assertEqual(found.kind, "comment")
        self.assertEqual(found.body_hash, hashlib.sha256(
            b"the body\nBvh-Intent: k-1").hexdigest(),
            "a lookup by key carries the content hash (J2)")

    def test_the_reply_delay_is_a_side_file_and_the_window_is_wide(self):
        path = self.roots.tmp / "tracker.json"
        tracker = durable_tracker.JsonTracker(path)
        durable_tracker.delay_path(path).write_text(
            json.dumps({"seconds": 0.6}), encoding="utf-8")
        started = time.perf_counter()
        tracker.comment("PROJ-1", "body\nBvh-Intent: k-2", "k-2")
        spent = time.perf_counter() - started
        self.assertGreaterEqual(spent, 0.55)
        self.assertLess(spent, 5.0)
        # the state was saved before the wait: a reader in another process sees
        # the comment although the writer has not answered yet
        self.assertEqual(len(durable_tracker.JsonTracker(path)
                             .comment_rows("PROJ-1")), 1)


class FakeFamily(GovCase):
    """The fake family, from a process that does not own its host or tracker."""

    def _external(self):
        host = fake_host.FakeHost(server_id="srv-ext",
                                  host_version="2.11.0",
                                  token="tok-ext-0123456789")
        host.add("session_900", ">> s7b/lane-a",
                 metadata={"bvh_lane": "s7b/lane-a"})
        host.start()
        self.addCleanup(host.stop)
        folder = self.roots.tmp / "host"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "srv-ext.json").write_text(json.dumps({
            "server_id": "srv-ext", "host": "127.0.0.1", "port": host.port,
            "pid": os.getpid(), "product": "kimi-code-desktop",
            "host_version": "2.11.0", "started_at": time.time(),
            "heartbeat_at": time.time() * 1000.0}), encoding="utf-8")
        (folder / "server.token").write_text(host.token + "\n",
                                             encoding="utf-8")
        return host, folder

    def test_an_external_host_and_a_durable_tracker_are_built(self):
        host, folder = self._external()
        path = self.roots.tmp / "tracker.json"
        family = adapters.build(
            "fake", config={"fake_host": str(folder),
                            "fake_tracker": str(path),
                            "host_ttl_seconds": 7})
        self.assertIsNone(family.session_host.fake,
                          "the family started a second host")
        self.assertIsInstance(family.tracker, durable_tracker.JsonTracker)
        self.assertEqual([one.session_id
                          for one in family.session_host.list_sessions()],
                         ["session_900"])
        self.assertEqual(float(family.session_host.ttl_seconds), 7.0)

    def test_the_default_is_still_the_in_process_pair(self):
        family = adapters.build("fake", config={})
        try:
            self.assertIsInstance(family.session_host.fake, fake_host.FakeHost)
            self.assertEqual(type(family.tracker).__name__, "StrictTracker")
            self.assertEqual(family.session_host.instance.path, "<memory>")
            self.assertEqual(float(family.session_host.ttl_seconds),
                             4 * 60 * 60)
        finally:
            family.session_host.fake.stop()


if __name__ == "__main__":
    unittest.main()
