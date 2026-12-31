"""R11 at the operator's path: `ops.py adopt` puts back a row a restore removed.

A restore of a backup older than a remote write removes the intent row of the
write that landed; the object stays on the host, and its key is the only thing
that finds it again. `accept-restore` names what the store does not know;
`ops.py adopt` reads the object again by that key, writes the row from what was
read and sends nothing, under the same lock a restore takes. A second call
adopts nothing, and the tick after it writes no second object.

Run: python -m unittest test_ops_adopt -v
"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

from _support import REPO_ROOT, import_package, run_module

import_package()
sys.path.insert(0, str(REPO_ROOT / "core"))
sys.path.insert(0, str(REPO_ROOT / "core" / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO_ROOT / "packages" / "arguspilot" / "gov"))

import adapter_doubles  # noqa: E402
import durable_tracker  # noqa: E402
import gov_kit  # noqa: E402
import ops  # noqa: E402
import resume  # noqa: E402
import state_schema  # noqa: E402

TICKET = adapter_doubles.TICKET
#: The tick's clock is the governor's own (a `Z` spelling); the restore,
#: accept and adopt take the store's (`YYYY-MM-DDTHH:MM:SS`, no offset), and
#: every one of them is later than the tick before it by more than the two
#: ticks `state_service.init_lock` counts as a running governor.
T1 = "2030-01-01T00:00:00Z"
T1_STORE = "2030-01-01T00:00:00"
T2 = "2030-01-02T01:00:00"
T3 = "2030-01-02T02:00:00Z"
T4 = "2030-01-02T03:00:00"
T5 = "2030-01-02T04:00:00"
T6 = "2030-01-03T05:00:00Z"


class World(gov_kit.GovCase):
    """The kit's governor world, with the file tracker a second process reads."""

    def setUp(self):
        super().setUp()
        # the kit's connection would keep the store's file open across the
        # restore's replacement of it (Windows refuses that); the world's own
        # reads open and close their own
        self.conn.close()
        self.tracker_path = self.roots.tmp / "tracker.json"
        durable_tracker.JsonTracker(self.tracker_path)
        self.over = {"fake_tracker": str(self.tracker_path),
                     "anchor_issue": TICKET, "anchor_author": "author",
                     "repo_checkout": None}
        self.config_path = self.roots.tmp / "config.json"
        self.config_path.write_text(
            json.dumps(self.roots.config(**self.over)), encoding="utf-8")

    def tick(self, at):
        """One tick of a governor started the way it ships; the clock is the
        governor's own and is set before the tick runs."""
        governor = self.governor(plans=False, **self.over)
        governor._clock.set(at)
        try:
            return governor.run_tick()
        finally:
            governor.close()

    def intents(self):
        conn = state_schema.open_control(self.roots.db, create=False)
        try:
            return sorted((row["key"], row["state"]) for row in conn.execute(
                "SELECT key, state FROM remote_write_intents"))
        finally:
            conn.close()

    def adopts(self):
        conn = state_schema.open_control(self.roots.db, create=False)
        try:
            return [row["payload"] for row in conn.execute(
                "SELECT payload FROM events WHERE entity_type='remote_write' "
                "AND id LIKE 'adopt:%' ORDER BY seq")]
        finally:
            conn.close()

    def comments(self):
        return durable_tracker.JsonTracker(self.tracker_path).comment_rows(TICKET)

    def adopt(self, key, at=T5):
        """The shipped command, in its own process."""
        return run_module("ops.py", "adopt", "--state", str(self.roots.state),
                          "--db", str(self.roots.db), "--config",
                          str(self.config_path), "--key", key, "--ticket",
                          TICKET, "--actor", "owner", "--reason",
                          "the restore forgot this page", "--now", at)


class TheWholeWay(World):
    """backup, remote write, restore, accept-restore, adopt, tick (plan R11)."""

    def test_a_restore_forgets_a_page_and_adopt_puts_it_back(self):
        # 1. the backup, older than the write
        taken = ops.backup_now(self.roots.state, db_path=self.roots.db,
                               now=T1_STORE)
        self.assertEqual(taken["backup"]["state"], "taken", taken)
        backup = Path(taken["backup"]["path"])
        # 2. the remote write: the changed release is one page under its key
        changed = Path(self.roots.release) / "gov" / "tick.py"
        changed.write_text(changed.read_text(encoding="utf-8")
                           + "# the drill's change\n", encoding="utf-8")
        first = self.tick(T1)
        delivered = [one for one in first.pages
                     if one.get("code") == "release_changed"]
        self.assertEqual([one["state"] for one in delivered], ["delivered"],
                         first.pages)
        key = delivered[0]["key"]
        self.assertTrue(key.startswith("bvh:page:release_changed:"), key)
        self.assertEqual(self.intents(), [(key, "CONFIRMED")])
        # 3. the restore of the older backup: the row is gone, the object stays
        restored = ops.restore(self.roots.state, backup=backup, replace=True,
                               drill_id="drill-adopt", now=T2,
                               db_path=self.roots.db)
        self.assertEqual(restored["drill"]["outcome"], "passed", restored)
        self.assertEqual(self.intents(), [])
        conn = state_schema.open_control(self.roots.db, create=False)
        try:
            self.assertEqual(resume.restore_state(conn)["state"], "unaccepted")
        finally:
            conn.close()
        self.assertEqual(len([one for one in self.comments()
                              if one["key"] == key]), 1)
        # 4. the tick of the restored store: nothing is sent, and the anchor
        #    the store no longer holds is withheld (the post accept-restore takes)
        second = self.tick(T3)
        refused = [one for one in second.pages
                   if one.get("code") == "release_changed"]
        self.assertEqual(len(refused), 1, second.pages)
        self.assertEqual(refused[0]["state"], "refused", second.pages)
        self.assertIn("not been accepted", refused[0]["detail"])
        self.assertEqual(second.anchor.get("state"), "withheld", second.anchor)
        self.assertTrue(second.anchor.get("deviations"), second.anchor)
        # 5. accept-restore names what the store does not know
        accepted = ops.accept_restore(self.roots.state, actor="owner",
                                      reason="the drill's own act", now=T4,
                                      db_path=self.roots.db)
        self.assertTrue(accepted["acceptance"])
        # 6. adopt, through the shipped command: the row is back
        done = self.adopt(key)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        answer = json.loads(done.stdout)
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(answer["key"], key)
        self.assertEqual(answer["state"], "CONFIRMED")
        self.assertEqual(self.intents(), [(key, "CONFIRMED")])
        self.assertEqual(len(self.adopts()), 1)
        # 7. a second call adopts nothing and writes nothing
        again = self.adopt(key)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        refused_again = json.loads(again.stdout)
        self.assertEqual(refused_again["code"], "request_id_reused")
        self.assertEqual(self.intents(), [(key, "CONFIRMED")])
        self.assertEqual(len(self.adopts()), 1)
        # 8. the next tick writes no second comment under the key
        before = self.comments()
        third = self.tick(T6)
        after = self.comments()
        self.assertEqual(len([one for one in after if one["key"] == key]), 1,
                         after)
        self.assertEqual(len([one for one in after if one["key"] == key]),
                         len([one for one in before if one["key"] == key]))
        # the tick's own page attempt is answered from the row, named
        paged = [one for one in third.pages
                 if one.get("code") == "release_changed"]
        self.assertEqual(len(paged), 1, third.pages)
        self.assertEqual(paged[0]["state"], "refused", third.pages)
        self.assertEqual(paged[0]["code_"], "request_id_reused", third.pages)


if __name__ == "__main__":
    unittest.main()
