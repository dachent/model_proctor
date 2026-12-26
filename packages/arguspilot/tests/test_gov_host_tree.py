#!/usr/bin/env python3
"""GOV-4: a started lane's tree is written on its lease, and the host is never killed.

The stop reads the processes a launcher recorded on a lane's session lease
(role ≠ governor/host) and hands only those to the killer; the plan's GOV-4 for
a lane in a host session is the host's cancel plus a read-back, and the governor
never kills the host. A start therefore writes the one process it can name —
the host instance the lane's turns run in, with its creation time (R24) — on
the lane's lease, and `upkeep.started` keeps that row out of the killer's list.

Run: python -m unittest discover -s packages/arguspilot/tests
     -p "test_gov_host_tree.py" -v
"""
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG = _HERE.parent
_REPO = _PKG.parents[1]
_CORE = _REPO / "core"
for _path in (_HERE, _PKG, str(_PKG / "gov"), _CORE, _CORE / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import gov_kit  # noqa: E402, F401


class HostTree(gov_kit.GovCase):
    """One start through the tick; the lease's process rows, and the killer's list."""

    def test_a_start_writes_the_host_it_runs_in_on_the_lane_s_lease(self):
        governor = self.governor()
        report = self.tick(governor)
        started = [one for one in report.dispatch.get("started") or ()
                   if one.get("state") == "started"]
        self.assertTrue(started, report.dispatch)
        one = started[0]
        written = one.get("host_process") or {}
        self.assertEqual(written.get("state"), "written", one.get("host_process"))
        self.assertEqual(written.get("role"), "host", written)
        sid = one["session_id"]
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        self.assertIsNotNone(row, "no session row for the started lane")
        rows = self.conn.execute(
            "SELECT pid, created_at, role FROM lease_processes WHERE lease_id=?",
            (row["lease_id"],)).fetchall()
        hosts = [mine for mine in rows if str(mine["role"]) == "host"]
        self.assertEqual(len(hosts), 1, rows)
        self.assertEqual(int(hosts[0]["pid"]), int(written.get("pid")))
        self.assertIsNotNone(hosts[0]["created_at"],
                             "the host's row carries no creation time (R24)")
        # the killer never ends the host: nothing of this lease is its tree
        import upkeep
        handed = upkeep.started(self.conn, [{"lease_id": row["lease_id"]}])
        self.assertEqual(handed, [], handed)

    def test_the_killer_still_takes_a_launcher_s_row(self):
        """A row any other role names is the tree, and only such rows are handed."""
        import subprocess
        import sys
        import time
        governor = self.governor()
        report = self.tick(governor)
        started = [one for one in report.dispatch.get("started") or ()
                   if one.get("state") == "started"]
        self.assertTrue(started, report.dispatch)
        sid = started[0]["session_id"]
        row = self.conn.execute("SELECT lease_id FROM sessions WHERE sid=?",
                                (sid,)).fetchone()
        import interfaces as ifc
        import upkeep
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait(timeout=30)))
        identity = ifc.ProcessIdentity(sleeper.pid,
                                       ifc.process_creation_time(sleeper.pid))
        self.conn.execute(
            "INSERT INTO lease_processes(lease_id, pid, created_at, role) "
            "VALUES(?, ?, ?, ?)",
            (row["lease_id"], identity.pid, identity.created_at, "run"))
        self.conn.commit()
        handed = upkeep.started(self.conn, [{"lease_id": row["lease_id"]}])
        self.assertEqual([(mine.pid, mine.created_at) for mine in handed],
                         [(identity.pid, identity.created_at)], handed)


if __name__ == "__main__":
    import unittest
    unittest.main()
