#!/usr/bin/env python3
"""S4-O50 follow-up: a task definition that cannot be read as UTF-8 is rebuilt.

S4 repair review 20, third row: the repeat install compares `<gov>/task.json`
with the definition it would write, and bytes that are not UTF-8 raised
`UnicodeDecodeError` out of the comparison, so the damaged file stayed. The
sibling reader `_definition_principal` already treats what cannot be read as
absent (`except (OSError, ValueError)`); the definition is the same kind of
record, so a file that cannot be read as UTF-8 is built again, as one that is
not JSON already is.

Node in this file:

* `UnreadableDefinition` -- one shipped install, then `ff fe 80` written over
  `task.json`; the repeat install exits 0 with no traceback, rewrites the
  definition the record names (the same three name checks the shipped repeat
  makes), runs no second tick and withdraws no event, and a second repeat
  leaves the rebuilt bytes alone.
"""
import json
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
for _path in (str(_REPO / "core"), str(_REPO / "packages" / "arguspilot"),
              str(_REPO / "packages" / "arguspilot" / "gov"), str(_HERE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import test_store_upgrade_pointer as o38  # noqa: E402

#: Three bytes that no UTF-8 reader accepts: `ff` is never a leading byte.
DAMAGED = b"\xff\xfe\x80"


def norm(value):
    return os.path.normcase(os.path.normpath(str(value)))


class UnreadableDefinition(o38.Fixture):
    """A `task.json` that is not UTF-8 is rebuilt like one that is not JSON."""

    def task_path(self):
        return type(self).gov / "task.json"

    def task(self):
        return json.loads(self.task_path().read_text(encoding="utf-8"))

    def test_a_task_definition_that_is_not_utf8_is_rebuilt(self):
        self.old_store()
        self.install_rev1()
        run, body = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-700:]
                         + (run.stderr or "")[-700:])
        self.assertEqual((body or {}).get("state"), "upgraded", body)
        record = self.record()
        self.task()                       # a complete definition to damage
        pointer_before = self.pointer.read_bytes()
        events = o38.rows(Path(record["store"]))

        self.task_path().write_bytes(DAMAGED)
        again, answer = self.install()
        self.assertEqual(again.returncode, 0, (again.stdout or "")[-700:]
                         + (again.stderr or "")[-700:])
        self.assertNotIn("Traceback", again.stderr or "")
        self.assertIs((answer or {}).get("repeat"), True, answer)
        # nothing twice, nothing withdrawn
        self.assertEqual(self.pointer.read_bytes(), pointer_before)
        self.assertEqual(o38.rows(Path(record["store"])), events,
                         "a repeat ran a second tick")
        # the definition is a complete object naming the record's release
        task = self.task()
        folder = type(self).gov / "releases" / record["revision"]
        self.assertEqual(norm(Path(task["command"]).parent.parent),
                         norm(folder), task)
        self.assertIn(norm(folder), norm(task["arguments"]), task)
        config = json.loads(Path(record["config"]).read_text(encoding="utf-8"))
        self.assertEqual(norm(Path(config["manifest"]).parent), norm(folder),
                         task)
        # the damaged file named no principal, so the rebuilt one keeps none
        self.assertIsNone(task["principal"], task)
        # and the rebuilt text is what the next repeat compares equal
        rebuilt = self.task_path().read_bytes()
        third, _ = self.install()
        self.assertEqual(third.returncode, 0, (third.stdout or "")[-700:]
                         + (third.stderr or "")[-700:])
        self.assertEqual(self.task_path().read_bytes(), rebuilt)


if __name__ == "__main__":
    unittest.main()
