#!/usr/bin/env python3
"""LED-2#2: a failed schema change brings the old release back.

The clause (plan line 131/664): a schema change runs on a copy; the old file and
the old release stay until the new governor completes a tick, and come back if it
does not. The reader's objection was that the pinned installer node expected the
newly pointed release to stay authorized after a failed tick, and that the schema
tests exercised the old database only.

Two nodes, one release build. The first upgrades an old release already in force
to a release whose first tick does not complete; the second to a release whose
fifth migration **raises** after writing. Both run the shipped
`gov/install_release.py` as a process, and both assert that the release record
still names the old release byte for byte, that the old store is untouched, that
the new schema's copy is gone, and that the old release still ticks.

Run: python -m unittest discover -s packages/arguspilot/tests -p "test_proof3_release_rollback.py" -v
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import test_store_upgrade_pointer as fixture  # noqa: E402

#: The fifth migration the third release carries: it writes one column, then
#: fails, so the upgrade's own preparation raises inside its transaction.
RAISING = '''
CONTROL_MIGRATIONS = tuple(CONTROL_MIGRATIONS) + (
    Migration(5, "the fixture's failing fifth", (
        "ALTER TABLE schema_meta ADD COLUMN proof3_probe TEXT",
        "ALTER TABLE no_such_table ADD COLUMN x TEXT",
    )),
)
CONTROL_VERSION = 5
'''


class FailedSchema(fixture.Fixture):
    def failing_release(self):
        """Commit the source with the raising fifth migration; return its sha.

        The append is undone after the test: the installer process imports the
        source tree's own `state_schema`, so the first test (a failed tick) must
        find the tree without it.
        """
        schema = self.source / "core" / "state_schema.py"
        original = schema.read_bytes()
        self.addCleanup(schema.write_bytes, original)
        schema.write_text(schema.read_text(encoding="utf-8") + RAISING,
                          encoding="utf-8")
        fixture.git(["add", "-A"], self.source)
        fixture.git(["-c", "user.email=fixture@example.invalid",
                     "-c", "user.name=fixture", "commit", "-q", "-m",
                     "a failing fifth migration"], self.source)
        return fixture.git(["rev-parse", "HEAD"], self.source).strip()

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

    def test_a_migration_exception_keeps_the_old_release(self):
        """A schema change that raises mid-migration keeps the old release.

        The fixture's own fifth migration succeeds; the reader's objection was
        that no case exercised release selection after a migration
        **exception**. This release's fifth writes one column and then fails, so
        preparation itself refuses, and the old release must stay the one in
        force.
        """
        self.old_store()
        self.install_rev1()
        before_record = self.pointer.read_bytes()
        before_store = fixture.digest(self.store)
        run, body = self.install(revision=self.failing_release())
        self.assertNotEqual(run.returncode, 0,
                            (run.stdout or "")[-800:] + (run.stderr or "")[-800:])
        self.assertEqual(fixture.governor(self.pointer), self.rev1, body)
        self.assertEqual(self.pointer.read_bytes(), before_record,
                         "the failed migration moved the release record")
        self.assertEqual(fixture.digest(self.store), before_store,
                         "the failed migration wrote the old store")
        self.tick_of_the_record()


if __name__ == "__main__":
    unittest.main()
