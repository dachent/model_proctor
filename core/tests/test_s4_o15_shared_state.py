#!/usr/bin/env python3
"""AB-1#9 rewrite (S4-O15): before_b stops deleting, and every Part B attack is
a node here.

What changed: the used state folder is renamed whole to a new name beside it
(kept, named in the answer, never removed by this command) and the snapshot is
copied into a **new** empty folder at the old name -- no unlink, no pattern walk
over the live state, no write into an existing file. The digest of what was
taken lives beside the run record, not only inside the snapshot. A rename that
fails is a refusal and B does not start; every other check is made first.

Every state is a temporary folder and every sentinel is a temporary file.
"""
import ctypes
import json
import os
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

TOOL = _REPO / "packages" / "arguspilot" / "ab_spec.py"
_SHOP = []
_SPEC = []


def setUpModule():
    _SHOP.append(lib.Shop())


def tearDownModule():
    while _SHOP:
        _SHOP.pop().close()


def scene():
    """One honest sprint's spec, built by the fixture once."""
    if not _SPEC:
        line = _SHOP[0].line()
        line.pr(1, {lib.TEXT: '{"label": 2}\n'})
        _SHOP[0].flush()
        evidence = lib.Evidence(line)
        _SPEC.append(Path(evidence.write()))
    return _SPEC[0]


def repo_path():
    return str(json.loads(scene().read_text(encoding="utf-8"))["repo"]["path"])


def spec_for(state, snapshot, **changes):
    spec = json.loads(scene().read_text(encoding="utf-8"))
    spec["shared_state"] = {"path": str(state), "snapshot": str(snapshot)}
    spec.update(changes)
    return spec


def run(stage, spec):
    folder = Path(tempfile.mkdtemp(prefix="ab-o15-"))
    named = folder / "spec.json"
    named.write_text(json.dumps(spec), encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-B", str(TOOL), "--spec", str(named), "--stage", stage],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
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


def work_dir():
    return Path(tempfile.mkdtemp(prefix="ab-o15-state-"))


def state_folder(work):
    state = work / "shared"
    (state / "deep").mkdir(parents=True)
    (state / "ledger.txt").write_bytes(b"before A\n")
    (state / "deep" / "row.bin").write_bytes(b"\x00\x01")
    return state


def kept_folder(state, answer):
    """The folder the restore set aside, from the answer's own words."""
    text = str(answer.get("state") or "")
    start = text.find(state.name + ".before-b-")
    if start < 0:
        return None
    end = start + len(state.name + ".before-b-") + 12
    return state.parent / text[start:end]


def short_name(path):
    """Windows' own 8.3 spelling, or None where this volume keeps none."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    size = kernel.GetShortPathNameW(str(path), None, 0)
    if not size:
        return None
    buffer = ctypes.create_unicode_buffer(size)
    if not kernel.GetShortPathNameW(str(path), buffer, size):
        return None
    return buffer.value if buffer.value and buffer.value != str(path) else None


class Attacks(unittest.TestCase):
    """Each Part B finding, on the shipped command."""

    def test_a_backslash_question_state_naming_the_repository_is_refused(self):
        work = work_dir()
        repo = Path(repo_path())
        sentinel = repo / "precious_local.dat"
        sentinel.write_bytes(b"REPO_SENTINEL\n")
        self.addCleanup(lambda: sentinel.unlink(missing_ok=True))
        done, answer = run("before_a", spec_for("\\\\?\\" + str(repo),
                                                work / "snapshot"))
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_state_unsafe", answer.get("codes") or [], answer)
        self.assertEqual(sentinel.read_bytes(), b"REPO_SENTINEL\n")

    def test_an_8_3_short_name_of_the_repository_is_refused(self):
        repo = Path(repo_path())
        short = short_name(repo)
        if short is None:
            self.skipTest("this volume keeps no 8.3 name for the fixture folder")
        work = work_dir()
        done, answer = run("before_a", spec_for(short, work / "snapshot"))
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_state_unsafe", answer.get("codes") or [], answer)

    def test_a_hard_link_inside_the_state_never_writes_outside(self):
        work = work_dir()
        outside = work / "outside"
        outside.mkdir()
        victim = outside / "victim.txt"
        victim.write_bytes(b"OUTSIDE_VICTIM_SECRET\n")
        state = work / "shared"
        state.mkdir()
        os.link(str(victim), str(state / "ledger.txt"))
        spec = spec_for(state, work / "snapshot")
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (state / "ledger.txt").unlink()
        (state / "added.txt").write_bytes(b"from A\n")
        done, answer = run("before_b", spec)
        self.assertEqual(victim.read_bytes(), b"OUTSIDE_VICTIM_SECRET\n",
                         "the hard link wrote through to a file outside")
        # the take captured the linked file's own bytes (the link IS that file)
        self.assertEqual((state / "ledger.txt").read_bytes(),
                         b"OUTSIDE_VICTIM_SECRET\n", answer)

    def test_a_junction_swapped_in_after_the_take_is_refused(self):
        work = work_dir()
        outside = work / "outside"
        outside.mkdir()
        (outside / "precious.txt").write_bytes(b"OUTSIDE_PRECIOUS\n")
        state = state_folder(work)
        spec = spec_for(state, work / "snapshot")
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        junction = state / "sub"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction),
                               str(outside)], capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest("this folder cannot make a junction")
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        done, answer = run("before_b", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_state_unsafe", answer.get("codes") or [], answer)
        self.assertEqual((outside / "precious.txt").read_bytes(),
                         b"OUTSIDE_PRECIOUS\n")

    def test_a_snapshot_edited_after_the_take_is_not_the_take(self):
        work = work_dir()
        state = state_folder(work)
        snapshot = work / "snapshot"
        spec = spec_for(state, snapshot)
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (snapshot / "ledger.txt").write_bytes(b"DIRTY_FROM_A\n")
        marker = snapshot / ab_files.SHARED_MARKER
        body = json.loads(marker.read_text(encoding="utf-8"))
        import hashlib
        body["files"]["ledger.txt"] = hashlib.sha256(
            b"DIRTY_FROM_A\n").hexdigest()
        marker.write_text(json.dumps(body), encoding="utf-8")
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        done, answer = run("before_b", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_snapshot_changed", answer.get("codes") or [], answer)
        self.assertFalse(answer.get("may_start_b"), answer)

    def test_a_refusal_touches_nothing_and_writes_no_record(self):
        work = work_dir()
        state = state_folder(work)
        snapshot = work / "snapshot"
        spec = spec_for(state, snapshot)
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (state / "new_from_a.txt").write_bytes(b"from A\n")
        broken = json.loads(json.dumps(spec))
        broken["runs"]["reference"] = {"report": str(work / "not-there.json")}
        done, answer = run("before_b", broken)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertTrue(answer.get("codes"), answer)
        self.assertTrue((state / "new_from_a.txt").is_file(),
                        "a refusal deleted the state")
        self.assertFalse(list(work.glob("shared.before-b-*")),
                         "a refusal set the state aside")
        record = ab_files.record_path(spec["shared_state"], spec.get("runs"))
        self.assertFalse(Path(str(record) + ".restored").exists(),
                         "a refusal wrote a restore record")

    def test_the_used_folder_is_kept_named_and_never_removed(self):
        work = work_dir()
        state = state_folder(work)
        spec = spec_for(state, work / "snapshot")
        run("before_a", spec)
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        kept = kept_folder(state, answer)
        self.assertIsNotNone(kept, answer)
        self.assertTrue(kept.is_dir(), "the used folder was not kept")
        self.assertEqual((kept / "cache.bin").read_bytes(), b"a run's leftovers")
        self.assertFalse((state / "cache.bin").exists())
        again, second = run("before_b", spec)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(len(list(work.glob("shared.before-b-*"))), 1,
                         "a second run set a second folder aside")
        self.assertTrue(kept.is_dir(), "the kept folder was removed")

    def test_a_crash_between_the_rename_and_the_copy_finishes_next_run(self):
        work = work_dir()
        state = state_folder(work)
        spec = spec_for(state, work / "snapshot")
        run("before_a", spec)
        record = ab_files.record_path(spec["shared_state"], spec.get("runs"))
        taken = json.loads(Path(record).read_text(encoding="utf-8"))["taken"]
        kept = state.with_name("%s.before-b-%s" % (state.name, taken[:12]))
        (state / "cache.bin").write_bytes(b"a run's leftovers")
        os.rename(str(state), str(kept))
        done, answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(state.is_dir(), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"before A\n")
        self.assertTrue(kept.is_dir(), "the kept folder was withdrawn")
        self.assertEqual(len(list(work.glob("shared.before-b-*"))), 1, answer)

    def test_a_state_that_drifts_after_before_b_is_not_judged(self):
        # S4-O23 H-1: the check belongs before B and its result is in the record;
        # after B the live folder is B's to change, and the record is what is read.
        work = work_dir()
        state = state_folder(work)
        spec = spec_for(state, work / "snapshot")
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        done, _answer = run("before_b", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (state / "drifted.txt").write_bytes(b"after the restore\n")
        done, answer = run("before_compare", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("ok"), answer)

    def test_the_state_holding_the_markers_own_name_is_refused(self):
        work = work_dir()
        state = state_folder(work)
        (state / ab_files.SHARED_MARKER).write_text("{}", encoding="utf-8")
        done, answer = run("before_a", spec_for(state, work / "snapshot"))
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_state_unsafe", answer.get("codes") or [], answer)

    def test_a_record_that_cannot_be_read_is_held_and_named(self):
        work = work_dir()
        state = state_folder(work)
        spec = spec_for(state, work / "snapshot")
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        record = ab_files.record_path(spec["shared_state"], spec.get("runs"))
        Path(record).write_text("not json", encoding="utf-8")
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        done, answer = run("before_b", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_restore_unproven", answer.get("codes") or [], answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"A wrote here\n")

    def test_a_case_only_spelling_of_the_state_is_the_same_folder(self):
        work = work_dir()
        state = work / "SharedState"
        state.mkdir()
        (state / "ledger.txt").write_bytes(b"before A\n")
        spec = spec_for(state, work / "snapshot")
        done, _answer = run("before_a", spec)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        spelled = {"path": str(work / "sharedstate"),
                   "snapshot": spec["shared_state"]["snapshot"]}
        same = dict(spec)
        same["shared_state"] = spelled
        done, answer = run("before_b", same)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"before A\n")


if __name__ == "__main__":
    unittest.main()
