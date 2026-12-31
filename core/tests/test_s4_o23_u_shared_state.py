#!/usr/bin/env python3
"""AB-1 (S4-O23 round 2, Part U): four small rules around the shared-state restore.

U-1: on a fresh `before_b` the used state is always set aside and rebuilt, even
when its bytes already equal the snapshot; the byte-equal shortcut serves only a
recorded retry. U-2: the restore record is replaced whole through a temp file, so
a crash while the done record is written leaves the staged one intact. U-3: a
missing folder is not an empty one: a missing snapshot is refused, and a state
that goes missing after the restore is rebuilt. U-4: the record's name hashes the
case-folded path, never asking the disk for its spelling.

Every state and snapshot is a temporary folder; every sentinel a temporary file.
The command is the shipped `ab_spec.py` and `sprint_ab.py collect`, as processes.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CORE = _HERE.parent
_REPO = _CORE.parent
sys.path.insert(0, str(_CORE))
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_REPO / "packages" / "arguspilot"))

import ab_acceptance_lib as lib  # noqa: E402
import ab_files  # noqa: E402

SPEC = _REPO / "packages" / "arguspilot" / "ab_spec.py"
COLLECT = _CORE / "sprint_ab.py"
_SHOP = []
_LINE = []


def setUpModule():
    _SHOP.append(lib.Shop())
    line = _SHOP[0].line()
    line.pr(1, {lib.TEXT: '{"label": 2}\n'})
    _SHOP[0].flush()
    _LINE.append(line)


def tearDownModule():
    while _SHOP:
        _SHOP.pop().close()


def honest_spec():
    evidence = lib.Evidence(_LINE[0])
    return json.loads(Path(evidence.write()).read_text(encoding="utf-8"))


def worked(spec, work=None, name="shared", empty=False):
    """The spec with a fresh state and snapshot; `empty` leaves the state with no files."""
    work = work or Path(tempfile.mkdtemp(prefix="ab-u-state-"))
    state = work / name
    state.mkdir()
    if not empty:
        (state / "deep").mkdir()
        (state / "ledger.txt").write_bytes(b"before A\n")
        (state / "deep" / "row.bin").write_bytes(b"\x00\x01")
    snapshot = work / (name + "-snapshot")
    spec = json.loads(json.dumps(spec))
    spec["shared_state"] = {"path": str(state), "snapshot": str(snapshot)}
    return spec, state, snapshot, work


def run(stage, spec, env=None):
    folder = Path(tempfile.mkdtemp(prefix="ab-u-spec-"))
    named = folder / "spec.json"
    named.write_text(json.dumps(spec), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-B", str(SPEC), "--spec", str(named), "--stage", stage],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})})
    answer = {}
    text = done.stdout or ""
    start = text.find("{")
    while start != -1:
        try:
            answer = json.loads(text[start:])
            break
        except ValueError:
            start = text.find("{", start + 1)
    return done, answer


def collected(spec):
    folder = Path(tempfile.mkdtemp(prefix="ab-u-collect-"))
    named = folder / "spec.json"
    named.write_text(json.dumps(spec), encoding="utf-8")
    out = folder / "record.json"
    done = subprocess.run(
        [sys.executable, "-B", str(COLLECT), "collect", str(named), "--out", str(out)],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    record = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else {}
    return done, record


def record_of(spec):
    return ab_files.record_path(spec["shared_state"], spec.get("runs"))


def restore_doc(record):
    return json.loads(Path(str(record) + ".restored").read_text(encoding="utf-8"))


def before_b_folders(work, name="shared"):
    staging = name + ".before-b-new-"
    return sorted(one for one in work.glob(name + ".before-b-*")
                  if one.is_dir() and not one.name.startswith(staging))


RECORD_CRASH = '''import builtins
import os
from pathlib import Path

_left = os.environ.get("BVH_CRASH_RECORD")
if _left:
    _seen = [0]
    _open = builtins.open
    _write_text = Path.write_text

    def _count(where):
        if ".restored" not in where:
            return False
        _seen[0] += 1
        return _seen[0] == int(_left)

    def _crashing_open(file, mode="r", *args, **kwargs):
        if "w" in str(mode) and _count(str(file)):
            handle = _open(file, mode, *args, **kwargs)
            handle.write('{\\n "schema": "bvh.ab.restore/1",')
            handle.flush()
            os._exit(9)
        return _open(file, mode, *args, **kwargs)

    def _crashing_write_text(self, data, *args, **kwargs):
        if _count(str(self)):
            _write_text(self, data[:34], *args, **kwargs)
            os._exit(9)
        return _write_text(self, data, *args, **kwargs)

    builtins.open = _crashing_open
    Path.write_text = _crashing_write_text
'''


def record_crash_env(write_number=2):
    """A startup hook that kills the shipped command during one record write."""
    folder = Path(tempfile.mkdtemp(prefix="ab-u-hook-"))
    (folder / "sitecustomize.py").write_text(RECORD_CRASH, encoding="utf-8")
    return {"PYTHONPATH": str(folder),
            "BVH_CRASH_RECORD": str(write_number)}


class FreshAside(unittest.TestCase):
    """U-1: a fresh before_b sets the used state aside, even when bytes match."""

    def test_a_fresh_before_b_always_sets_the_used_state_aside(self):
        spec, state, snapshot, work = worked(honest_spec())
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        outside = work / "outside"
        outside.mkdir()
        victim = outside / "victim.bin"
        victim.write_bytes(b"\x00\x01")
        (state / "deep" / "row.bin").unlink()
        os.link(str(victim), str(state / "deep" / "row.bin"))
        os.chmod(str(state / "ledger.txt"), 0o444)

        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        kept = restore_doc(record_of(spec)).get("kept")
        self.assertTrue(kept, "a fresh before_b kept nothing: %s" % (answer,))
        self.assertFalse(os.path.samefile(str(victim), str(state / "deep" / "row.bin")),
                         "the state A left (its hard link) was not rebuilt")
        self.assertEqual(victim.read_bytes(), b"\x00\x01")
        mode = (state / "ledger.txt").stat().st_mode
        self.assertTrue(mode & stat.S_IWUSR,
                        "the read-only file A left was carried into B's state")
        self.assertTrue((Path(kept) / "deep" / "row.bin").is_file(),
                        "the used state was not kept whole")
        self.assertEqual(len(before_b_folders(work)), 1, answer)


class WholeRecord(unittest.TestCase):
    """U-2: the done record replaces the staged one whole, after a crash too."""

    def test_a_crash_while_the_done_record_is_written_leaves_the_retry_working(self):
        spec, state, snapshot, work = worked(honest_spec())
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        done, _answer = run("before_b", spec, env=record_crash_env(2))
        self.assertEqual(done.returncode, 9, done.stdout + done.stderr)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"before A\n",
                         "the crash came before the restore finished")
        kept = before_b_folders(work)
        self.assertEqual(len(kept), 1, kept)
        self.assertEqual((kept[0] / "cache.bin").read_bytes(), b"a run's leftovers")

        record = record_of(spec)
        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual(restore_doc(record).get("stage"), "done")
        self.assertFalse(Path(str(record) + ".restored.new").exists(),
                         "the temp record survived the retry")
        done, answer = run("before_compare", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        done, collected_record = collected(spec)
        self.assertTrue(((collected_record.get("facts") or {}).get("shared_state")
                         or {}).get("ok"), collected_record.get("facts"))


class Missing(unittest.TestCase):
    """U-3: a folder that is not there is not an empty folder."""

    def test_a_missing_snapshot_is_refused(self):
        spec, state, snapshot, work = worked(honest_spec(), empty=True)
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (state / "from_a.txt").write_bytes(b"from A\n")
        shutil.rmtree(snapshot)
        done, answer = run("before_b", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_restore_unproven", answer.get("codes") or [], answer)
        self.assertTrue((state / "from_a.txt").is_file(),
                        "a missing snapshot moved the state")
        self.assertEqual(before_b_folders(work), [])

    def test_a_state_that_goes_missing_after_the_restore_is_rebuilt(self):
        spec, state, snapshot, work = worked(honest_spec(), empty=True)
        run("before_a", spec)
        done, _answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        kept = before_b_folders(work)
        self.assertEqual(len(kept), 1, kept)
        shutil.rmtree(state)
        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertTrue(state.is_dir(), "the repeat said ok over a missing state")
        self.assertEqual(len(before_b_folders(work)), 1,
                         "the repeat set a second folder aside")
        done, answer = run("before_compare", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        done, collected_record = collected(spec)
        self.assertTrue(((collected_record.get("facts") or {}).get("shared_state")
                         or {}).get("ok"), collected_record.get("facts"))


class NameCase(unittest.TestCase):
    """U-4: the record's name is found when the snapshot is spelled in another case."""

    def test_the_record_is_found_from_another_case_of_the_snapshot_parent(self):
        work = Path(tempfile.mkdtemp(prefix="ab-u-case-"))
        parent = work / "SnapParent"
        parent.mkdir()
        state = work / "shared"
        state.mkdir()
        (state / "ledger.txt").write_bytes(b"before A\n")
        spelled = work / "snapparent" / "MySnap"
        spec = honest_spec()
        spec["shared_state"] = {"path": str(state), "snapshot": str(spelled)}
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        done, _answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        shutil.move(str(parent), str(work / "SnapMoved"))
        done, answer = run("before_compare", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("ok"), answer)
        done, collected_record = collected(spec)
        self.assertTrue(((collected_record.get("facts") or {}).get("shared_state")
                         or {}).get("ok"), collected_record.get("facts"))


if __name__ == "__main__":
    unittest.main()
