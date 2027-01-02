#!/usr/bin/env python3
"""AB-1#9: the command takes the shared state before A and puts it back before B.

`ab_spec.py --stage before_a` takes the declared state; `--stage before_b` puts
it back, compares by hash and only then answers `may_start_b`. `collect` reads
the two acts' own records. A claim in the spec is never believed.

Every state is a temporary folder; the guards are exercised on paths no run may
declare, and no real folder is touched.
"""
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
import sprint_ab  # noqa: E402

TOOL = _REPO / "packages" / "arguspilot" / "ab_spec.py"
_SPEC = []
_SHOP = []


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
        _SPEC.append((evidence, Path(evidence.write())))
    evidence, spec_path = _SPEC[0]
    return evidence, spec_path


def run(stage, spec):
    """The shipped command as a process: what the runner runs before A and before B."""
    run_dir = Path(tempfile.mkdtemp(prefix="ab-stage-"))
    named = run_dir / "spec.json"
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


class Stage(unittest.TestCase):
    """The act through the command: A changes, deletes and adds; B starts only when put back."""

    def spec(self, state, snapshot):
        _evidence, spec_path = scene()
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec["shared_state"] = {"path": str(state), "snapshot": str(snapshot)}
        return spec

    def test_a_change_a_delete_and_an_add_are_put_back_and_b_may_start(self):
        work = Path(tempfile.mkdtemp(prefix="ab-act-"))
        state = work / "shared"
        (state / "deep").mkdir(parents=True)
        (state / "ledger.txt").write_bytes(b"before A\n")
        (state / "deep" / "row.bin").write_bytes(b"\x00\x01")
        snapshot = work / "snapshot"
        spec = self.spec(state, snapshot)

        before_a, answer = run("before_a", spec)
        self.assertEqual(before_a.returncode, 0, before_a.stdout + before_a.stderr)
        self.assertTrue(answer.get("ok"), answer)
        self.assertIn("taken", answer.get("state") or "")

        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        (state / "deep" / "row.bin").unlink()
        (state / "cache.bin").write_bytes(b"a run's leftovers")

        before_b, answer = run("before_b", spec)
        self.assertEqual(before_b.returncode, 0, before_b.stdout + before_b.stderr)
        self.assertTrue(answer.get("ok"), answer)
        self.assertTrue(answer.get("may_start_b"), answer)
        self.assertEqual((state / "ledger.txt").read_bytes(), b"before A\n")
        self.assertEqual((state / "deep" / "row.bin").read_bytes(), b"\x00\x01")
        self.assertFalse((state / "cache.bin").exists())

    def test_a_before_b_without_a_taken_state_is_refused(self):
        work = Path(tempfile.mkdtemp(prefix="ab-notake-"))
        state = work / "shared"
        state.mkdir()
        (state / "ledger.txt").write_bytes(b"x\n")
        done, answer = run("before_b", self.spec(state, work / "snapshot"))
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertFalse(answer.get("may_start_b"), answer)
        self.assertIn("ab_restore_unproven", answer.get("codes") or [])

    def test_a_restore_that_cannot_finish_leaves_the_snapshot_and_refuses_b(self):
        work = Path(tempfile.mkdtemp(prefix="ab-broke-"))
        state = work / "shared"
        state.mkdir()
        (state / "ledger.txt").write_bytes(b"before A\n")
        snapshot = work / "snapshot"
        spec = self.spec(state, snapshot)
        run("before_a", spec)
        (state / "ledger.txt").write_bytes(b"A wrote here\n")
        (snapshot / "ledger.txt").write_bytes(b"someone edited the snapshot\n")
        done, answer = run("before_b", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertFalse(answer.get("may_start_b"), answer)
        self.assertIn("ab_snapshot_changed", answer.get("codes") or [])
        self.assertTrue((snapshot / "ledger.txt").is_file(), "the snapshot is left whole")
        self.assertEqual((state / "ledger.txt").read_bytes(), b"A wrote here\n",
                         "nothing was removed before the snapshot was checked")


class Guards(unittest.TestCase):
    """The folder the state names: each guard is a refusal by name."""

    def refusal(self, state, snapshot):
        work = Path(tempfile.mkdtemp(prefix="ab-guard-"))
        _evidence, spec_path = scene()
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec["shared_state"] = {"path": str(state), "snapshot": str(snapshot)}
        done, answer = run("before_a", spec)
        self.assertNotEqual(done.returncode, 0, "%s was taken" % state)
        self.assertIn("ab_state_unsafe", answer.get("codes") or [], answer)
        return answer

    def test_a_relative_path(self):
        self.refusal(Path("relative/state"), Path(tempfile.mkdtemp(prefix="g1-")) / "s")

    def test_a_folder_that_is_not_there(self):
        work = Path(tempfile.mkdtemp(prefix="g2-"))
        self.refusal(work / "missing", work / "snapshot")

    def test_a_state_with_a_junction_on_the_way(self):
        import subprocess
        work = Path(tempfile.mkdtemp(prefix="g3-"))
        real = work / "real"
        (real / "state").mkdir(parents=True)
        link = work / "way"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)],
                              capture_output=True, text=True)
        if made.returncode != 0:
            try:
                os.symlink(real, link, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("a junction or link cannot be made here")
        self.refusal(link / "state", work / "snapshot")

    def test_a_drive_root(self):
        self.refusal(Path(Path.cwd().anchor), Path(tempfile.mkdtemp(prefix="g4-")) / "s")

    def test_a_home_folder(self):
        self.refusal(Path.home(), Path(tempfile.mkdtemp(prefix="g5-")) / "s")

    def test_the_repository(self):
        _evidence, spec_path = scene()
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.refusal(Path(spec["repo"]["path"]),
                     Path(tempfile.mkdtemp(prefix="g6-")) / "s")

    def test_a_snapshot_inside_the_state(self):
        work = Path(tempfile.mkdtemp(prefix="g7-"))
        state = work / "shared"
        state.mkdir()
        self.refusal(state, state / "snapshot")

    def test_a_state_missing_from_the_spec(self):
        _evidence, spec_path = scene()
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec["shared_state"] = {"ok": True}
        done, answer = run("before_a", spec)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("ab_restore_failed", answer.get("codes") or [], answer)


class Collected(unittest.TestCase):
    """collect: the two acts' records are the answer; a claim is not."""

    def record(self, shared):
        _evidence, spec_path = scene()
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec["shared_state"] = shared
        altered = spec_path.with_name("state-spec-%d.json" % abs(hash(str(shared))))
        altered.write_text(json.dumps(spec), encoding="utf-8")
        return sprint_ab.collect(altered)

    def test_the_acts_records_are_the_answer(self):
        _evidence, spec_path = scene()
        shared = json.loads(spec_path.read_text(encoding="utf-8"))["shared_state"]
        record = self.record(shared)
        self.assertEqual(record["facts"]["shared_state"]["ok"], True,
                         record["facts"]["shared_state"])

    def test_a_claim_is_not_believed(self):
        record = self.record({"ok": True})
        self.assertEqual(record["facts"]["shared_state"]["ok"], False,
                         record["facts"]["shared_state"])
        self.assertEqual(sprint_ab.compare(record).reason, "restore_failed")

    def test_a_state_with_no_restore_record_is_not_restored(self):
        work = Path(tempfile.mkdtemp(prefix="ab-norec-"))
        state = work / "shared"
        state.mkdir()
        (state / "ledger.txt").write_bytes(b"a\n")
        snapshot = work / "snapshot"
        ab_files.take_state(state, snapshot, str(_REPO))
        record = self.record({"path": str(state), "snapshot": str(snapshot)})
        self.assertEqual(record["facts"]["shared_state"]["ok"], False,
                         record["facts"]["shared_state"])


if __name__ == "__main__":
    unittest.main()
