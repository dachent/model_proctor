#!/usr/bin/env python3
"""LED-2#2: a failed schema change brings the old release back.

The clause (plan line 131/664): a schema change runs on a copy; the old file and
the old release stay until the new governor completes a tick, and come back if it
does not. The reader's objection was that the pinned installer node expected the
newly pointed release to stay authorized after a failed tick, and that the schema
tests exercised the old database only.

This node upgrades an old release already in force to a release whose first tick
does not complete, through the shipped `gov/install_release.py` as a process, and
then asserts that the release record still names the old release byte for byte,
that the old store is untouched, that the new schema's copy is gone, and that
the old release still ticks on the store the record names.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof3_release_rollback.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_store_upgrade_pointer as fixture  # noqa: E402


class FailedSchema(fixture.Fixture):
    def test_a_failed_schema_change_puts_the_old_release_back(self):
        self.old_store()
        self.install_rev1()
        before_record = self.pointer.read_bytes()
        before_store = fixture.digest(self.store)
        wrapper = self.case / "failing_installer.py"
        wrapper.write_text(fixture.FAILED_WRAPPER % {
            "installer": str(self.installer2)}, encoding="utf-8")
        run, body = self.install(wrapper=wrapper)
        self.assertEqual(run.returncode, 4, (run.stdout or "")[-800:]
                         + (run.stderr or "")[-800:])
        self.assertEqual((body or {}).get("state"), "rolled_back", body)
        # the old release is the one in force, byte for byte
        self.assertEqual(fixture.governor(self.pointer), self.rev1, body)
        self.assertEqual(self.pointer.read_bytes(), before_record,
                         "the failed change moved the release record")
        # the old store is untouched, and the new schema's copy is gone
        self.assertEqual(fixture.digest(self.store), before_store,
                         "the failed change wrote the old store")
        self.assertFalse((self.state / "control.v5.db").exists(),
                         "the failed change left its copy behind")
        # the old release still ticks on the store the record names
        self.tick_of_the_record()


if __name__ == "__main__":
    unittest.main()
