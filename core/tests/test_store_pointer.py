#!/usr/bin/env python3
"""One answer to "which store is in force" (LED-1 R24, S4-O38).

The release record `<state>/authorized.json` — or the one a configuration names
in its `authorized` key — carries the release, its configuration and its store.
`state_service.store_path` is the one function every reader asks: the governor,
`ops.py`, `pin_g0.py`, the backup and restore verbs, the views and the scheduled
task. A record that is there and cannot be read refuses by name; a record that
is absent is the pre-upgrade layout, where the configuration's own `db` (or the
root's `control.db`) is the store.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parent
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

import interfaces as ifc  # noqa: E402
import state_service as svc  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="o38-pointer-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.old = self.state / "control.db"
        self.new = self.state / "control.v5.db"
        self.config = self.tmp / "config.json"

    def write_config(self, **over):
        body = {"db": str(self.old), "authorized": str(
            self.state / "authorized.json")}
        body.update(over)
        self.config.write_text(json.dumps(body), encoding="utf-8")
        return body

    def write_record(self, body):
        (self.state / "authorized.json").write_text(json.dumps(body),
                                                    encoding="utf-8")


class Resolution(Base):
    def test_a_record_names_the_store_over_the_configurations_db(self):
        self.write_config()
        self.write_record({"revision": "r" * 40, "config": str(self.config),
                           "store": str(self.new)})
        self.assertEqual(svc.store_path(self.state), self.new)
        self.assertEqual(svc.store_path(config=str(self.config)), self.new)
        self.assertEqual(svc.store_path(config=self.write_config()), self.new)

    def test_without_a_record_the_configuration_names_the_store(self):
        body = self.write_config()
        self.assertEqual(svc.store_path(self.state), self.old)
        self.assertEqual(svc.store_path(config=body), self.old)

    def test_without_a_record_or_configuration_the_root_owns_control_db(self):
        self.assertEqual(svc.store_path(self.state), self.state / "control.db")

    def test_a_broken_record_is_refused_by_name(self):
        self.write_config()
        for bad in (b"{", b"[1]", b'{"config": "/x"}',
                    b'{"revision": "r", "store": "relative.db"}'):
            (self.state / "authorized.json").write_bytes(bad)
            with self.assertRaises(ifc.InterfaceRefused, msg=repr(bad)) as caught:
                svc.store_path(self.state)
            self.assertEqual(caught.exception.code, ifc.SCHEMA_REFUSED,
                             repr(bad))

    def test_the_record_is_written_under_one_replace(self):
        target = self.state / "authorized.json"
        svc.write_authorized(target, {"revision": "r" * 40, "store": str(self.new)})
        body = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(body["revision"], "r" * 40)
        self.assertEqual(Path(body["store"]), self.new)
        self.assertFalse((self.state / "authorized.json.tmp").exists())


class Key(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="o38-root-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def test_the_state_roots_key_is_one_spelling(self):
        root = self.tmp / "state"
        root.mkdir()
        spellings = (str(root), str(root).upper(), str(root) + os.sep,
                     "\\\\?\\" + str(root))
        keys = {svc.root_key(one) for one in spellings}
        self.assertEqual(len(keys), 1, keys)
        names = {svc.GovernorLock(one).name for one in spellings}
        self.assertEqual(len(names), 1, names)


if __name__ == "__main__":
    unittest.main()
