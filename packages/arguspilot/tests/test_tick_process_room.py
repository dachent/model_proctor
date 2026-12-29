#!/usr/bin/env python3
"""The room a governor child is given, proven on the child itself (train 6's red).

GitHub's runner has ~25 GB free and the governor pauses below its 50 GB floor, so
a tick started as a process without the suite's room pauses a dispatch the suite
expects. This test asks the child what it read: `gov/tick.py --once` through
`gov_kit.child_env`, and the report's cap reading must be at or above the floor
(the kit's room), not the machine's figure. On a machine below the floor the same
run without the room (`BVH_TEST_ROOM=off`) pauses — that is the runner's fault,
and this is the test that catches it.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_tick_process_room.py" -v
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, _HERE)

import gov_kit  # noqa: E402
from gov_kit import GovCase  # noqa: E402

import interfaces as ifc  # noqa: E402
import preflight  # noqa: E402
import quota  # noqa: E402


class Room(GovCase):
    def _tick(self, governor_config):
        """One tick as its own process, through the kit's one child environment."""
        path = self.roots.tmp / "governor-room.json"
        path.write_text(json.dumps(governor_config), encoding="utf-8")
        done = subprocess.run(
            gov_kit.governor_start(gov_kit.GOV / "tick.py",
                                   ["--config", path, "--once"]),
            capture_output=True, text=True, timeout=180,
            env=gov_kit.child_env(), cwd=str(gov_kit.REPO))
        self.assertEqual(done.returncode, 0,
                         done.stdout[-800:] + done.stderr[-800:])
        return json.loads(done.stdout)

    def test_the_child_reads_the_kit_s_room_not_the_machine_s_disk(self):
        lock = self.roots.tmp / "versions.lock.json"
        observed = preflight.observe_all()
        licences = {"kimi_code": "proprietary", "superpowers": "MIT",
                    "gitleaks": "MIT", "python": "PSF-2.0"}
        components = {name: {"version": str((observed.get(name) or {}
                                             ).get("version") or "0"),
                             "licence": licences.get(name, "unknown"),
                             "sha256": None}
                      for name in preflight.REQUIRED}
        lock.write_text(json.dumps({"schema": "bvh.versions/v1",
                                    "components": components},
                                   indent=1, sort_keys=True), encoding="utf-8")
        report = self._tick(self.roots.config(lock=str(lock)))
        reading = (report.get("cap") or {}).get("reading") or {}
        free = reading.get("free_bytes")
        self.assertIsInstance(free, int, report.get("cap"))
        self.assertGreaterEqual(
            free, quota.DISK_FLOOR,
            "the child read %r bytes free: the room did not reach it, and the "
            "governor pauses below %r — on a 25 GB runner this tick pauses"
            % (free, quota.DISK_FLOOR))
        self.assertNotEqual((report.get("dispatch") or {}).get("state"),
                            "paused", report.get("dispatch"))


if __name__ == "__main__":
    unittest.main()
