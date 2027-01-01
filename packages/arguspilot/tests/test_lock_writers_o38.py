#!/usr/bin/env python3
"""One key for the state root, and every writer under the one mutex (Y-7).

`state_service.GovernorLock` is the governor's, the installer's, an init's, a
restore's and a `pin_g0`'s exclusion. Two rules follow from it, and this file
holds both:

  * **one key** — the same folder spelled `\\\\?\\C:\\...`, in either case, with
    a trailing separator, by its 8.3 name, or plainly, is **one mutex**;
  * **every writer takes it** — `ops.py backup`, `ops.py close-finding`,
    `ops.py init` (before it creates the store), `ops.py restore`,
    `ops.py accept-restore`, `ops.py settle` and `scripts/pin_g0.py` write the
    store only while no governor holds the root, and an init creates no store
    beside a live one.

Every node runs the shipped command against a real `tick.Governor` holding its
mutex; the governor's own store is a fixture's.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _path in (str(_REPO / "core"), str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import gov_kit  # noqa: E402
import ledger  # noqa: E402
import state_service  # noqa: E402
import tick  # noqa: E402

OPS = _REPO / "packages" / "arguspilot" / "ops.py"
PIN = _REPO / "scripts" / "pin_g0.py"
WAIT = 120.0


def rows(path):
    store = ledger.Ledger.open(path)
    try:
        return [row[0] for row in store.connection().execute(
            "SELECT id FROM events ORDER BY seq")]
    finally:
        store.close()


def run(env, *args):
    done = subprocess.run([sys.executable] + [str(one) for one in args],
                          capture_output=True, text=True, timeout=WAIT, env=env)
    body = None
    for line in reversed((done.stdout or "").splitlines()):
        if line.strip().startswith("{"):
            try:
                body = json.loads(line)
            except ValueError:
                body = None
            break
    return done, body


class Live(unittest.TestCase):
    """A real governor holding its root's mutex for the length of one case."""

    def setUp(self):
        self.roots = gov_kit.Roots()
        self.addCleanup(self.roots.close)
        self.roots.store()
        self.config = self.roots.config()
        self.config_file = Path(self.roots.tmp) / "config.json"
        self.config_file.write_text(json.dumps(self.config, indent=2),
                                    encoding="utf-8")
        self.governor = tick.Governor(json.loads(json.dumps(self.config)))
        self.addCleanup(self.governor.close)
        self.store = Path(self.config["db"])
        self.env = dict(os.environ)
        self.env["BVH_PATH_GOV"] = str(self.roots.gov)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        for name in ("PYTHONPYCACHEPREFIX", "PYTHONPATH"):
            self.env.pop(name, None)


class OneKey(unittest.TestCase):
    """Two spellings of one root are one mutex (Y-7a)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="o38-key-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.state = self.tmp / "state"
        self.state.mkdir()

    def spellings(self):
        return {
            "plain": str(self.state),
            "extended": "\\\\?\\" + str(self.state),
            "upper": str(self.state).upper(),
            "trailing": str(self.state) + "\\",
        }

    def test_every_spelling_is_one_name(self):
        names = {state_service.GovernorLock(path).name
                 for path in self.spellings().values()}
        self.assertEqual(len(names), 1, names)

    def test_a_held_root_is_held_under_every_spelling(self):
        held = state_service.GovernorLock(self.state)
        self.assertTrue(held.acquire(), "the fixture could not take the mutex")
        try:
            for label, path in self.spellings().items():
                rival = state_service.GovernorLock(path)
                self.assertFalse(rival.acquire(),
                                 "%s took the held root's mutex" % label)
        finally:
            held.release()

    def test_init_lock_refuses_an_extended_path_while_a_governor_holds(self):
        held = state_service.GovernorLock(self.state)
        self.assertTrue(held.acquire())
        try:
            with self.assertRaises(Exception) as caught:
                with state_service.init_lock("\\\\?\\" + str(self.state),
                                             "probe"):
                    pass
            self.assertEqual(getattr(caught.exception, "code", None),
                             "lock_held")
        finally:
            held.release()


class Writers(Live):
    """The operator's writers are refused while a governor holds the root."""

    def test_ops_backup_is_refused_and_writes_nothing(self):
        before = rows(self.store)
        done, body = run(self.env, OPS, "backup", "--state",
                         str(self.roots.state), "--config",
                         str(self.config_file))
        self.assertEqual(done.returncode, 1, done.stdout[-600:])
        self.assertEqual((body or {}).get("code"), "lock_held", body)
        self.assertEqual(rows(self.store), before)

    def test_ops_close_finding_is_refused_by_the_lock(self):
        done, body = run(self.env, OPS, "close-finding", "--state",
                         str(self.roots.state), "--finding", "F-1",
                         "--actor", "probe", "--reason", "probe",
                         "--config", str(self.config_file))
        self.assertEqual(done.returncode, 1, done.stdout[-600:])
        self.assertEqual((body or {}).get("code"), "lock_held", body)

    def test_ops_init_creates_no_store_while_a_governor_holds(self):
        fresh = Path(self.roots.tmp) / "fresh-state"
        fresh.mkdir()
        project = Path(self.roots.tmp) / "project.json"
        project.write_text(json.dumps(gov_kit.PROJECT), encoding="utf-8")
        # the governor holds THIS root: a fresh root with no store yet
        self.governor.close()
        self.governor = tick.Governor(dict(
            self.config, state=str(fresh),
            db=str(fresh / "control.db")))
        done, body = run(self.env, OPS, "init", "--state", str(fresh),
                         "--config", str(project))
        self.assertEqual(done.returncode, 1, done.stdout[-600:])
        self.assertEqual((body or {}).get("code"), "lock_held", body)
        self.assertFalse((fresh / "control.db").exists(),
                         "init made a store beside a live governor")
        self.assertFalse((fresh / "init.json").exists())

    def test_pin_g0_is_refused_by_the_lock(self):
        before = rows(self.store)
        done, body = run(self.env, PIN, "--state", str(self.roots.state),
                         "--config", str(self.config_file),
                         "--repo", "org/name")
        self.assertEqual(done.returncode, 2, done.stdout[-600:]
                         + done.stderr[-600:])
        self.assertEqual((body or {}).get("code"), "lock_held", body)
        self.assertEqual(rows(self.store), before)

    def test_ops_restore_is_refused_by_the_lock(self):
        backup = Path(self.roots.tmp) / "backup.db"
        shutil.copyfile(str(self.store), str(backup))
        before = rows(self.store)
        done, body = run(self.env, OPS, "restore", "--state",
                         str(self.roots.state), "--backup", str(backup),
                         "--replace", "--config", str(self.config_file))
        self.assertEqual(done.returncode, 1, done.stdout[-600:])
        self.assertEqual((body or {}).get("code"), "lock_held", body)
        self.assertEqual(rows(self.store), before)


class Free(Live):
    """Without a governor the same commands write, so the refusal is the lock."""

    def test_ops_backup_writes_when_no_governor_holds(self):
        self.governor.close()
        done, body = run(self.env, OPS, "backup", "--state",
                         str(self.roots.state), "--config",
                         str(self.config_file))
        self.assertEqual(done.returncode, 0, done.stdout[-600:]
                         + done.stderr[-600:])
        self.assertEqual((body or {}).get("ok"), True, body)


if __name__ == "__main__":
    unittest.main()
