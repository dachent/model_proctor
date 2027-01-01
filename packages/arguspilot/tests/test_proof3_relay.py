#!/usr/bin/env python3
"""RUN-2#4: two relays from sessions with one name stay apart and hold the work.

The clause (plan line 180/192, RUN-2's relay sentence): two sessions of one lane
may carry the same display name; their briefs are two files with two ids, and
when the words they pass on differ, the work that depends on the ruling is held.

The reader's objection was that the pinned identity node showed the first half
only, and that disabling the shipped conflict check left it green. This file
keeps the identity node at the shipped `brief.py write` command and adds the
other half at the governor's own tick: two relayed texts under one name, one
ruling, and the ticket does not start.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof3_relay.py" -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
for _path in (_HERE, _PKG, str(_PKG / "gov"), str(_REPO / "core"),
              str(_REPO / "core" / "tests")):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import adapter_doubles  # noqa: E402
import interfaces as ifc  # noqa: E402
import test_o6_relay_conflict as relay_fixture  # noqa: E402
from gov_kit import GovCase  # noqa: E402

BRIEF = _PKG / "brief.py"
TICKET = adapter_doubles.TICKET


class BriefIdentity(unittest.TestCase):
    """Two sessions, one name: two briefs, two relay ids."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="proof3-relay-"))
        self.addCleanup(__import__("shutil").rmtree, str(self.tmp), True)
        self.text = self.tmp / "brief.txt"
        self.text.write_text("the lane's brief\n", encoding="utf-8")

    def write(self, session):
        done = subprocess.run(
            [sys.executable, "-B", str(BRIEF), "write",
             "--text-file", str(self.text), "--folder", str(self.tmp / "out"),
             "--session-id", session, "--name", "lane-a",
             "--output", "report.json", "--limit", "timeout_s=600", "--json"],
            capture_output=True, text=True, timeout=120,
            env={key: value for key, value in os.environ.items()
                 if not key.upper().startswith("PYTHON")})
        answer = json.loads(done.stdout)
        self.assertEqual(done.returncode, 0, (answer, done.stderr[-400:]))
        return answer

    def test_two_same_named_sessions_get_distinct_briefs(self):
        one = self.write("session-one")
        two = self.write("session-two")
        self.assertEqual(one["name"] if "name" in one else "lane-a", "lane-a")
        self.assertNotEqual(one["relay_id"], two["relay_id"],
                            "two sessions of one lane share a relay id")
        self.assertNotEqual(one["path"], two["path"],
                            "two sessions of one lane share a brief file")
        self.assertNotEqual(one["digest"], two["digest"])
        first = Path(one["path"]).read_text(encoding="utf-8")
        second = Path(two["path"]).read_text(encoding="utf-8")
        self.assertIn("session: session-one", first)
        self.assertIn("session: session-two", second)

    def test_one_session_twice_is_one_relay(self):
        # the control: the id separates the sessions, not the act of writing
        one = self.write("session-one")
        again = self.write("session-one")
        self.assertEqual(one["relay_id"], again["relay_id"])
        self.assertEqual(one["digest"], again["digest"])


class SameNameHold(relay_fixture.Base):
    """Two relays under one display name, different words: the ticket is held."""

    def test_two_same_named_sessions_words_differ_and_hold_the_ticket(self):
        self.scope_ruling()
        governor = self.build()
        register = self.register
        # the same lane's two sessions: one display name, two session ids
        register.record_relay(ifc.Relay(
            relay_id="relay-a", session_id="s-1", session_name="lane-a", seq=1,
            ruling_claimed="SCOPE-1", text=relay_fixture.ONE, text_hash=""))
        register.record_relay(ifc.Relay(
            relay_id="relay-b", session_id="s-2", session_name="lane-a", seq=1,
            ruling_claimed="SCOPE-1", text=relay_fixture.OTHER, text_hash=""))
        report = self.tick(governor)
        state, one = self.decision(report)
        self.assertEqual(state, "refused", one)
        self.assertEqual(one.get("code"), "relay_conflict", one)
        self.assertIn("relay-a", one.get("detail") or "", one)
        self.assertIn("relay-b", one.get("detail") or "", one)
        self.assertNotIn("t-1", self.started(report),
                         report.dispatch["started"])

    def test_two_same_named_sessions_with_one_text_start_the_ticket(self):
        # the control for the hold: the same names, the same words, no conflict
        self.scope_ruling()
        governor = self.build()
        register = self.register
        register.record_relay(ifc.Relay(
            relay_id="relay-a", session_id="s-1", session_name="lane-a", seq=1,
            ruling_claimed="SCOPE-1", text=relay_fixture.ONE, text_hash=""))
        register.record_relay(ifc.Relay(
            relay_id="relay-b", session_id="s-2", session_name="lane-a", seq=1,
            ruling_claimed="SCOPE-1", text=relay_fixture.ONE, text_hash=""))
        report = self.tick(governor)
        self.assertIn("t-1", self.started(report),
                      report.dispatch["started"])


if __name__ == "__main__":
    unittest.main()
