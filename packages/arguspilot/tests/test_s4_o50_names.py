#!/usr/bin/env python3
"""S4-O50: a crash behind the switch cannot leave the operator's names on the
old release (S4 review round 2, BA-1).

Nodes in this file:

* `BehindTheSwitch` -- a shipped install killed after each step behind the one
  pointer replacement, then one repeated install: `arguspilot.cmd`,
  `runproctor.cmd` and `task.json` all name the record's release, the repeat
  runs no second tick and withdraws no event, and `backup` through the command
  works.
* `Unreadable` -- a record that cannot be read is held and named by the install
  and by the command, never a traceback and never a rewrite.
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

import test_store_upgrade_pointer as o38  # noqa: E402

WAIT = o38.WAIT
#: The steps behind the one `os.replace`: killing after any of them leaves the
#: record on the new release and none, one or all of the three files behind it.
BEHIND = ("_replace_pointer", "write_shims", "_write_switch",
          "_write_definition")


def norm(value):
    return os.path.normcase(os.path.normpath(str(value)))


def last_json(text):
    for line in reversed((text or "").splitlines()):
        if line.strip().startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


class BehindTheSwitch(o38.Fixture):
    """BA-1: one crash behind the switch, one repeat, all three on the record."""

    def fresh(self, tag):
        self.case = Path(tempfile.mkdtemp(prefix="f32-%s-" % tag))
        self.addCleanup(shutil.rmtree, str(self.case), True)
        self.state = self.case / "state"
        self.state.mkdir()
        self.store = self.state / "control.db"
        self.pointer = self.state / "authorized.json"

    def shim(self, name="arguspilot"):
        return type(self).gov / "bin" / (name + ".cmd")

    def run_shim(self, *args):
        done = subprocess.run(["cmd", "/c", str(self.shim())] + list(args),
                              env=self.env, capture_output=True, text=True,
                              timeout=WAIT)
        return done, last_json(done.stdout)

    def crash_at(self, point):
        args = list(type(self).argv_for(type(self).gov, self.state,
                                        type(self).rev2))
        return o38.cli(self.env, point, *args, program=type(self).crash)

    def release(self, revision):
        return type(self).gov / "releases" / revision

    def task(self):
        return json.loads((type(self).gov / "task.json").read_text("utf-8"))

    def test_a_kill_behind_the_switch_and_one_repeat_name_the_record_release(
            self):
        for point in BEHIND:
            with self.subTest(point=point):
                self.fresh(point.strip("_"))
                wanted = self.old_store()
                self.install_rev1()
                self.assertEqual(o38.governor(self.pointer), type(self).rev1)
                killed, _ = self.crash_at(point)
                self.assertEqual(killed.returncode, 99,
                                 (killed.stdout or "")[-600:]
                                 + (killed.stderr or "")[-600:])
                record = json.loads(self.pointer.read_text("utf-8"))
                self.assertEqual(record["revision"], type(self).rev2)
                store = Path(record["store"])
                before = o38.rows(store)
                pointer_before = self.pointer.read_bytes()

                again, body = self.install()
                self.assertEqual(again.returncode, 0,
                                 (again.stdout or "")[-700:]
                                 + (again.stderr or "")[-700:])
                self.assertIs((body or {}).get("repeat"), True, body)
                # nothing twice, nothing withdrawn
                self.assertEqual(o38.rows(store), before,
                                 "a repeat ran a second tick")
                self.assertEqual(o38.rows(self.store), wanted,
                                 "the old store lost an event")
                self.assertEqual(self.pointer.read_bytes(), pointer_before)
                # all three names are the record's release
                folder = self.release(type(self).rev2)
                for name in ("arguspilot", "runproctor"):
                    text = self.shim(name).read_text("utf-8",
                                                     errors="replace")
                    self.assertIn(norm(folder), norm(text),
                                  "%s.cmd still names the old release after "
                                  "one repeated install" % name)
                task = self.task()
                self.assertEqual(norm(Path(task["command"]).parent.parent),
                                 norm(folder), task)
                self.assertIn(norm(folder), norm(task["arguments"]), task)
                config = json.loads(Path(record["config"]).read_text("utf-8"))
                self.assertEqual(norm(Path(config["manifest"]).parent),
                                 norm(folder), task)
                # and backup through the command works
                done, answer = self.run_shim("backup", "--state",
                                             str(self.state))
                self.assertEqual(done.returncode, 0,
                                 (done.stdout or "")[-700:]
                                 + (done.stderr or "")[-700:])
                self.assertIs((answer or {}).get("ok"), True, answer)

    def test_a_repeat_with_the_names_already_right_writes_nothing(self):
        self.old_store()
        self.install_rev1()
        run, _ = self.install()
        self.assertEqual(run.returncode, 0, (run.stdout or "")[-700:])
        shims = {name: self.shim(name).read_bytes()
                 for name in ("arguspilot", "runproctor")}
        task = (type(self).gov / "task.json").read_bytes()
        second, body = self.install()
        self.assertEqual(second.returncode, 0, (second.stdout or "")[-700:])
        self.assertIs((body or {}).get("repeat"), True, body)
        for name, before in shims.items():
            self.assertEqual(self.shim(name).read_bytes(), before, name)
        self.assertEqual((type(self).gov / "task.json").read_bytes(), task)


class Unreadable(o38.Fixture):
    """BA-1: what cannot be read is held and named, never rewritten."""

    def shim(self, name="arguspilot"):
        return type(self).gov / "bin" / (name + ".cmd")

    def test_a_record_that_cannot_be_read_is_held_and_named(self):
        self.old_store()
        self.install_rev1()
        shims = {name: self.shim(name).read_bytes()
                 for name in ("arguspilot", "runproctor")}
        task = (type(self).gov / "task.json").read_bytes()
        self.pointer.write_text("{ not the record", encoding="utf-8")
        run, body = self.install()
        self.assertEqual(run.returncode, 2,
                         (run.stdout or "")[-700:] + (run.stderr or "")[-700:])
        self.assertEqual((body or {}).get("code"), "schema_refused", body)
        self.assertNotIn("Traceback", run.stderr or "")
        for name, before in shims.items():
            self.assertEqual(self.shim(name).read_bytes(), before, name)
        self.assertEqual((type(self).gov / "task.json").read_bytes(), task)
        done = subprocess.run(["cmd", "/c", str(self.shim()), "status",
                               "--state", str(self.state)],
                              env=self.env, capture_output=True, text=True,
                              timeout=WAIT)
        answer = last_json(done.stdout)
        self.assertEqual(done.returncode, 1,
                         (done.stdout or "")[-700:] + (done.stderr or "")[-700:])
        self.assertEqual((answer or {}).get("code"), "schema_refused", answer)
        self.assertNotIn("Traceback", done.stderr or "")


if __name__ == "__main__":
    unittest.main()
