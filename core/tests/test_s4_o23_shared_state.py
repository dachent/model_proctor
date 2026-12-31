#!/usr/bin/env python3
"""AB-1 (S4-O23): the restore's check stands before B, and after B only its record.

The check "is the state as it was" belongs before B starts and its result goes
into the record beside the run records; after B only that record is judged,
never the live folder, because B writes in it. One record, no copies beside the
snapshot. The kept folder is named per run and noted in the record before the
rename; the fresh copy is built whole beside the state, checked, and only then
renamed in; a retry reads the record to find where the last attempt stood; a
state A deleted is rebuilt; the record may not lie inside the state; a refusal
is named, never a traceback.

Every state and every snapshot is a temporary folder; every sentinel is a
temporary file. The command is the shipped `ab_spec.py` and the shipped
`sprint_ab.py collect`, run as processes.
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
    """A spec whose two A reports, candidate and host are honest; the state is fresh."""
    evidence = lib.Evidence(_LINE[0])
    return json.loads(Path(evidence.write()).read_text(encoding="utf-8"))


def fresh(spec, work=None, name="shared"):
    """The same spec with a fresh state and snapshot in their own folder."""
    work = work or Path(tempfile.mkdtemp(prefix="ab-o23-state-"))
    state = work / name
    (state / "deep").mkdir(parents=True)
    (state / "ledger.txt").write_bytes(b"before A\n")
    (state / "deep" / "row.bin").write_bytes(b"\x00\x01")
    spec = json.loads(json.dumps(spec))
    spec["shared_state"] = {"path": str(state),
                            "snapshot": str(work / (name + "-snapshot"))}
    return spec, state, Path(spec["shared_state"]["snapshot"]), work


def run(stage, spec, env=None):
    """The shipped command as a process: before_a, before_b or before_compare."""
    folder = Path(tempfile.mkdtemp(prefix="ab-o23-spec-"))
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
    """The shipped `sprint_ab.py collect`, and the record it wrote."""
    folder = Path(tempfile.mkdtemp(prefix="ab-o23-collect-"))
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
    """The one record beside the runs, by the product's own function."""
    return ab_files.record_path(spec["shared_state"], spec.get("runs"))


def restore_doc(record):
    """The restore's record, as written (staged or done)."""
    named = Path(str(record) + ".restored")
    return json.loads(named.read_text(encoding="utf-8"))


def kept_of(record):
    kept = restore_doc(record).get("kept")
    return Path(kept) if kept else None


def before_b_folders(work, name="shared"):
    """Every folder beside the state that a restore set aside (never a staging one)."""
    staging = name + ".before-b-new-"
    return sorted(one for one in work.glob(name + ".before-b-*")
                  if one.is_dir() and not one.name.startswith(staging))


def bytes_under(folder):
    out = {}
    for one in sorted(Path(folder).rglob("*")):
        if one.is_file():
            out[one.relative_to(folder).as_posix()] = one.read_bytes()
    return out


HOOK = '''import builtins
import os
_left = os.environ.get("BVH_CRASH_OPEN")
if _left:
    _real_open = builtins.open
    _left = [int(_left)]

    def _open(file, mode="r", *args, **kwargs):
        if "x" in str(mode) and _left:
            _left[0] -= 1
            if _left[0] == 0:
                _real_open(file, mode, *args, **kwargs)
                os._exit(9)
        return _real_open(file, mode, *args, **kwargs)

    builtins.open = _open
if os.environ.get("BVH_CRASH_RENAME"):
    _real_rename = os.rename

    def _rename(one, two):
        _real_rename(one, two)
        os._exit(9)

    os.rename = _rename
'''


def crash_env(kind, count=0):
    """A startup hook that kills the shipped command at one point (a real crash)."""
    folder = Path(tempfile.mkdtemp(prefix="ab-o23-hook-"))
    (folder / "sitecustomize.py").write_text(HOOK, encoding="utf-8")
    env = {"PYTHONPATH": str(folder)}
    env["BVH_CRASH_RENAME" if kind == "rename" else "BVH_CRASH_OPEN"] = (
        "1" if kind == "rename" else str(count))
    return env


class Normal(unittest.TestCase):
    """The whole run the earlier build never ran: A writes, B writes, both say ok."""

    def test_a_writes_b_writes_before_compare_and_collect_say_ok(self):
        spec, state, snapshot, work = fresh(honest_spec())
        done, answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("ok"), answer)

        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        (state / "deep" / "row.bin").unlink()

        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"before A\n")
        self.assertEqual((state / "deep" / "row.bin").read_bytes(), b"\x00\x01")
        self.assertFalse((state / "cache.bin").exists())

        # arm B runs on the restored state and writes in it: the state both arms
        # share is B's to change after before_b as well
        (state / "ledger.txt").write_bytes(b"written by arm B\n")
        (state / "b-output.txt").write_bytes(b"from B\n")

        done, answer = run("before_compare", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("ok"), answer)
        self.assertEqual(answer.get("codes"), [])

        done, record = collected(spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        facts = (record.get("facts") or {}).get("shared_state") or {}
        self.assertTrue(facts.get("ok"), facts)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"written by arm B\n",
                         "the collect judged the live folder and stopped B's arm")

    def test_the_live_state_after_b_is_not_judged_only_its_record(self):
        spec, state, snapshot, work = fresh(honest_spec())
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        record = record_of(spec)
        done_record = restore_doc(record)
        self.assertEqual(done_record.get("stage"), "done", done_record)
        # B leaves the state in a shape the snapshot never had
        shutil.rmtree(state)
        (state.parent / "drifted-elsewhere").mkdir(exist_ok=True)
        state.mkdir()
        (state / "only-b.txt").write_bytes(b"B's own state\n")

        done, answer = run("before_compare", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("ok"), answer)
        done, collected_record = collected(spec)
        self.assertTrue(((collected_record.get("facts") or {}).get("shared_state")
                         or {}).get("ok"), collected_record.get("facts"))


class OneRecord(unittest.TestCase):
    """H-2: one record beside the run records; the copies beside the snapshot go."""

    def test_forged_files_beside_the_snapshot_are_no_restore(self):
        spec, state, snapshot, work = fresh(honest_spec())
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        files = {one.relative_to(state).as_posix():
                 ab_files.sha256_file(one)
                 for one in sorted(state.rglob("*")) if one.is_file()}
        dirs = [one.relative_to(state).as_posix()
                for one in sorted(state.rglob("*")) if one.is_dir()]
        forged = {"path": str(state), "files": files, "dirs": dirs, "taken": "x",
                  "kept": str(work / "never")}
        Path(str(snapshot) + ".take.json").write_text(
            json.dumps(dict(forged, schema="bvh.ab.shared-state/1")),
            encoding="utf-8")
        Path(str(snapshot) + ".restored.json").write_text(
            json.dumps(forged), encoding="utf-8")
        self.assertFalse(snapshot.exists())
        done, answer = run("before_compare", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_restore_failed", answer.get("codes") or [], answer)
        done, record = collected(spec)
        self.assertFalse(((record.get("facts") or {}).get("shared_state")
                          or {}).get("ok"), record.get("facts"))

    def test_a_corrupt_restore_record_is_held_and_named(self):
        spec, state, snapshot, work = fresh(honest_spec())
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        record = record_of(spec)
        Path(str(record) + ".restored").write_text("not json", encoding="utf-8")
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        before = bytes_under(state)
        done, answer = run("before_b", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_restore_failed", answer.get("codes") or [], answer)
        self.assertIn("cannot be read", answer.get("detail") or "")
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(bytes_under(state), before, "a held record moved the state")
        self.assertEqual(before_b_folders(work), [])

    def test_no_copy_travels_beside_the_snapshot(self):
        spec, state, snapshot, work = fresh(honest_spec())
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        done, _answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(Path(str(snapshot) + ".take.json").exists())
        self.assertFalse(Path(str(snapshot) + ".restored.json").exists())
        record = record_of(spec)
        self.assertTrue(Path(str(record) + ".restored").is_file())
        self.assertEqual(restore_doc(record).get("stage"), "done")


class Names(unittest.TestCase):
    """H-3: a kept folder of this run's own name, never a name already taken."""

    def test_a_decoy_at_the_old_digest_name_is_never_taken_for_ours(self):
        spec, state, snapshot, work = fresh(honest_spec())
        run("before_a", spec)
        taken = json.loads(record_of(spec).read_text(encoding="utf-8"))["taken"]
        decoy = work / ("shared.before-b-%s" % taken[:12])
        decoy.write_bytes(b"")
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        kept = kept_of(record_of(spec))
        self.assertIsNotNone(kept, answer)
        self.assertNotEqual(kept, decoy, "the decoy's name was taken as ours")
        self.assertTrue(decoy.is_file())
        self.assertEqual(decoy.read_bytes(), b"")
        self.assertEqual((kept / "cache.bin").read_bytes(), b"a run's leftovers")
        self.assertEqual(len(before_b_folders(work)), 1, answer)

    def test_a_second_sprint_on_the_same_clean_state_keeps_its_own_folder(self):
        spec, state, snapshot, work = fresh(honest_spec())
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"sprint 1 A\n")
        done, _answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        kept1 = kept_of(record_of(spec))
        self.assertEqual((kept1 / "ledger.txt").read_bytes(), b"sprint 1 A\n")

        second = json.loads(json.dumps(spec))
        second["shared_state"] = {"path": str(state),
                                  "snapshot": str(work / "snapshot-2")}
        done, _answer = run("before_a", second)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (state / "ledger.txt").write_bytes(b"sprint 2 A\n")
        done, answer = run("before_b", second)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        kept2 = kept_of(record_of(second))
        self.assertNotEqual(kept1, kept2, "a second run took the first run's name")
        self.assertEqual((kept1 / "ledger.txt").read_bytes(), b"sprint 1 A\n")
        self.assertEqual((kept2 / "ledger.txt").read_bytes(), b"sprint 2 A\n")
        self.assertEqual(len(before_b_folders(work)), 2, answer)


class Crash(unittest.TestCase):
    """H-4: built whole and checked, then renamed in; a retry finds where it stood."""

    def test_a_state_a_deleted_is_rebuilt(self):
        spec, state, snapshot, work = fresh(honest_spec())
        run("before_a", spec)
        shutil.rmtree(state)
        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"before A\n")
        self.assertEqual((state / "deep" / "row.bin").read_bytes(), b"\x00\x01")
        self.assertEqual(before_b_folders(work), [], "nothing was there to keep")

    def test_a_crash_mid_copy_is_finished_by_a_second_run(self):
        spec, state, snapshot, work = fresh(honest_spec())
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        done, answer = run("before_b", spec, env=crash_env("open", count=2))
        self.assertEqual(done.returncode, 9, done.stdout + done.stderr)
        record = record_of(spec)
        staged = restore_doc(record)
        self.assertEqual(staged.get("stage"), "staged", staged)
        self.assertTrue(Path(staged["new"]).is_dir(), staged)
        self.assertTrue((state / "cache.bin").is_file(),
                        "the crash set the state aside before the copy was checked")
        self.assertEqual(before_b_folders(work), [], staged)

        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"before A\n")
        self.assertFalse((state / "cache.bin").exists())
        kept = kept_of(record)
        self.assertEqual((kept / "cache.bin").read_bytes(), b"a run's leftovers")
        self.assertFalse(Path(staged["new"]).exists(), "the staging folder survived")
        self.assertEqual(len(before_b_folders(work)), 1, answer)
        self.assertEqual(restore_doc(record).get("stage"), "done")

    def test_a_crash_after_the_used_folder_is_set_aside_withdraws_nothing(self):
        spec, state, snapshot, work = fresh(honest_spec())
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        done, _answer = run("before_b", spec, env=crash_env("rename"))
        self.assertEqual(done.returncode, 9, done.stdout + done.stderr)
        record = record_of(spec)
        staged = restore_doc(record)
        self.assertEqual(staged.get("stage"), "staged", staged)
        kept = Path(staged["kept"])
        self.assertFalse(state.exists(), "the crash left the state in place")
        self.assertEqual((kept / "cache.bin").read_bytes(), b"a run's leftovers")
        self.assertTrue(Path(staged["new"]).is_dir(), staged)

        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"before A\n")
        self.assertEqual((kept / "cache.bin").read_bytes(), b"a run's leftovers",
                         "the second run withdrew the kept folder")
        self.assertEqual(len(before_b_folders(work)), 1,
                         "the second run set a second folder aside")
        self.assertEqual(kept_of(record), kept)
        self.assertEqual(restore_doc(record).get("stage"), "done")


class Place(unittest.TestCase):
    """H-5 and H-6: where the copy and the record stand, and a named refusal."""

    def test_a_junction_planted_in_the_fresh_copy_is_refused(self):
        spec, state, snapshot, work = fresh(honest_spec())
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        done, _answer = run("before_b", spec, env=crash_env("open", count=2))
        self.assertEqual(done.returncode, 9, done.stdout + done.stderr)
        staging = Path(restore_doc(record_of(spec))["new"])
        outside = work / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_bytes(b"OUTSIDE_PRECIOUS\n")
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(staging / "link"),
                               str(outside)], capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest("this folder cannot make a junction")
        done, answer = run("before_b", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_state_unsafe", answer.get("codes") or [], answer)
        self.assertEqual((outside / "precious.txt").read_bytes(), b"OUTSIDE_PRECIOUS\n")
        self.assertEqual((state / "ledger.txt").read_bytes(), b"A wrote here\n",
                         "the state moved before the fresh copy was checked")
        self.assertEqual(before_b_folders(work), [])

    def test_a_record_inside_the_state_is_refused(self):
        spec, state, snapshot, work = fresh(honest_spec())
        inside = state / "runs" / "report.json"
        spec["runs"]["reference"]["report"] = str(inside)
        before = bytes_under(state)
        done, answer = run("before_a", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_state_unsafe", answer.get("codes") or [], answer)
        self.assertFalse(list(state.glob("ab-shared-state-*.json")),
                         "the record was written inside the state")
        self.assertEqual(bytes_under(state), before)

    def test_a_take_copy_already_beside_the_snapshot_is_no_crash(self):
        spec, state, snapshot, work = fresh(honest_spec())
        decoy = Path(str(snapshot) + ".take.json")
        decoy.write_text("decoy\n", encoding="utf-8")
        done, answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("ok"), answer)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(decoy.read_text(encoding="utf-8"), "decoy\n")
        self.assertTrue(snapshot.is_dir())


if __name__ == "__main__":
    unittest.main()
